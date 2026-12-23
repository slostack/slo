"""``PipxGitInstaller`` — pipx install from a git release tag, with a scripted ``CommandRunner``."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Mapping

import pytest

from src.cli.pipx_git_install import (
    CompletedCommand,
    NoReleaseTagError,
    PipxGitInstaller,
    PipxGitSource,
    PrerequisiteMissingError,
    SubprocessCommandRunner,
)
from tests.cli.command_runner_stubs import (
    ScriptedAnswer,
    ScriptedCommandRunner,
    failed,
    ok,
    pipx_list_json,
)

SOURCE: PipxGitSource = PipxGitSource(repo_url="https://example.invalid/r.git", subdirectory="python")


def installer_with(
    *,
    answers: Mapping[tuple[str, str], list[ScriptedAnswer]] | None = None,
    programs: Mapping[str, str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> PipxGitInstaller:
    """Real installer over scripted programs."""
    runner: ScriptedCommandRunner = ScriptedCommandRunner(answers=answers or {}, programs=programs or {})
    return PipxGitInstaller(runner=runner, environ=environ or {})


def installed_with(*, installer: PipxGitInstaller) -> dict[str, str]:
    """Install SOURCE and return the environment pipx received."""
    installer.install(source=SOURCE, ref="v0.1.0")
    runner: ScriptedCommandRunner = installer.runner  # type: ignore[assignment]
    return runner.commands(program="pipx", subcommand="install")[0].env


class TestSubprocessCommandRunner:
    """The production runner, over real processes: the seam every other test replaces."""

    def _run(
        self, *, code: str, capture_output: bool = True, timeout_seconds: float | None = None
    ) -> CompletedCommand:
        return SubprocessCommandRunner().run(
            args=[sys.executable, "-c", code],
            env={"RUNNER_MARK": "from-env"},
            capture_output=capture_output,
            timeout_seconds=timeout_seconds,
        )

    def test_passes_only_the_given_environment_and_returns_a_failing_exit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("RUNNER_LEAK", "leaked")
        code: str = (
            "import os, sys; print(os.environ['RUNNER_MARK'], 'RUNNER_LEAK' in os.environ); sys.exit(3)"
        )
        assert self._run(code=code) == CompletedCommand(returncode=3, stdout="from-env False\n")

    def test_streams_to_the_terminal_when_not_capturing(self, capfd: pytest.CaptureFixture[str]) -> None:
        completed: CompletedCommand = self._run(code="print('progress')", capture_output=False)
        assert completed == CompletedCommand(returncode=0, stdout="")
        assert capfd.readouterr().out == "progress\n"

    def test_raises_when_the_deadline_passes(self) -> None:
        with pytest.raises(subprocess.TimeoutExpired):
            self._run(code="import time; time.sleep(30)", timeout_seconds=0.2)

    def test_raises_when_the_program_is_missing(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            SubprocessCommandRunner().run(
                args=[str(tmp_path / "absent")], env={}, capture_output=True, timeout_seconds=None
            )


class TestPipxGitSource:
    def test_requirement_names_the_subdirectory_only_when_there_is_one(self) -> None:
        assert SOURCE.requirement(ref="v1.0.0") == (
            "git+https://example.invalid/r.git@v1.0.0#subdirectory=python"
        )
        root: PipxGitSource = PipxGitSource(repo_url="https://example.invalid/r.git", subdirectory="")
        assert root.requirement(ref="main") == "git+https://example.invalid/r.git@main"


class TestLatestReleaseTag:
    def test_picks_the_numerically_highest_tag(self) -> None:
        tags: str = (
            "abc\trefs/tags/v0.2.0\n"
            "def\trefs/tags/v0.10.1\n"
            "ghi\trefs/tags/v0.3.2\n"
            "jkl\trefs/tags/not-a-version\n"
            "mno\trefs/tags/v0.10.0\n"
        )
        installer: PipxGitInstaller = installer_with(answers={("git", "ls-remote"): [ok(stdout=tags)]})
        assert installer.latest_release_tag(repo_url=SOURCE.repo_url) == "v0.10.1"

    def test_raises_when_there_is_no_release_tag(self) -> None:
        installer: PipxGitInstaller = installer_with(answers={("git", "ls-remote"): [ok()]})
        with pytest.raises(NoReleaseTagError, match="no vX.Y.Z release tags found on"):
            installer.latest_release_tag(repo_url=SOURCE.repo_url)

    def test_raises_called_process_error_when_git_fails(self) -> None:
        installer: PipxGitInstaller = installer_with(answers={("git", "ls-remote"): [failed(returncode=128)]})
        with pytest.raises(subprocess.CalledProcessError):
            installer.latest_release_tag(repo_url=SOURCE.repo_url)


class TestInstalledVersion:
    def _installer(self, *, answer: ScriptedAnswer) -> PipxGitInstaller:
        return installer_with(answers={("pipx", "list"): [answer]})

    def test_returns_the_listed_version_or_none(self) -> None:
        installer: PipxGitInstaller = self._installer(
            answer=ok(stdout=pipx_list_json(versions={"tool": "0.1.0"}))
        )
        assert installer.installed_version(package="tool") == "0.1.0"
        assert installer.installed_version(package="other") is None

    def test_raises_when_pipx_list_fails(self) -> None:
        installer: PipxGitInstaller = self._installer(answer=failed(returncode=1))
        with pytest.raises(subprocess.CalledProcessError):
            installer.installed_version(package="tool")

    @pytest.mark.parametrize("stdout", ["not json", "[]", '{"venvs": {"tool": {}}}'])
    def test_raises_value_error_on_unreadable_output(self, stdout: str) -> None:
        with pytest.raises(ValueError):
            self._installer(answer=ok(stdout=stdout)).installed_version(package="tool")


class TestRequirePipx:
    def test_passes_when_pipx_is_on_path(self) -> None:
        installer_with(programs={"pipx": "/stub/pipx"}).require_pipx()

    def test_raises_naming_pipx_when_missing(self) -> None:
        with pytest.raises(PrerequisiteMissingError) as raised:
            installer_with().require_pipx()
        assert raised.value.program == "pipx"


class TestUvBackend:
    """pipx is forced to pip only when ``uv`` is on PATH but does not run."""

    def _backend(self, *, uv: ScriptedAnswer | None, environ: Mapping[str, str]) -> str | None:
        answers: dict[tuple[str, str], list[ScriptedAnswer]] = {("pipx", "install"): [ok()]}
        if uv is not None:
            answers[("uv", "--version")] = [uv]
        installer: PipxGitInstaller = installer_with(
            answers=answers, programs={} if uv is None else {"uv": "/x/uv"}, environ=environ
        )
        return installed_with(installer=installer).get("PIPX_DEFAULT_BACKEND")

    def test_absent_uv_is_not_broken(self) -> None:
        assert self._backend(uv=None, environ={}) is None

    def test_runnable_uv_is_not_broken(self) -> None:
        assert self._backend(uv=ok(stdout="uv 0.5.0"), environ={}) is None

    @pytest.mark.parametrize("answer", [failed(returncode=127), OSError("stale shim")])
    def test_failing_uv_forces_pip(self, answer: ScriptedAnswer) -> None:
        assert self._backend(uv=answer, environ={}) == "pip"

    def test_respects_the_callers_backend(self) -> None:
        environ: dict[str, str] = {"PIPX_DEFAULT_BACKEND": "uv"}
        assert self._backend(uv=failed(returncode=127), environ=environ) == "uv"


class TestPinnedPython:
    def test_uses_concrete_pyenv_interpreter(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PYENV_ROOT", str(tmp_path))
        monkeypatch.delenv("SLO_PYTHON_VERSION", raising=False)
        interpreter: Path = tmp_path / "versions" / "3.11.7" / "bin" / "python3.11"
        interpreter.parent.mkdir(parents=True)
        interpreter.write_text("#!/bin/sh\n")
        interpreter.chmod(0o755)
        assert installer_with().pinned_python() == str(interpreter)

    def test_falls_back_to_path_python311(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PYENV_ROOT", str(tmp_path))
        installer: PipxGitInstaller = installer_with(programs={"python3.11": "/usr/bin/python3.11"})
        assert installer.pinned_python() == "/usr/bin/python3.11"


class TestInstall:
    def test_builds_the_force_install_command(self) -> None:
        installer: PipxGitInstaller = installer_with(answers={("pipx", "install"): [ok()]})
        installer.install(source=SOURCE, ref="v0.1.0")
        runner: ScriptedCommandRunner = installer.runner  # type: ignore[assignment]
        call = runner.calls[0]
        assert call.args == (
            "pipx",
            "install",
            "--force",
            "--python",
            installer.pinned_python(),
            SOURCE.requirement(ref="v0.1.0"),
        )
        assert call.capture_output is False
        assert call.env["GIT_TERMINAL_PROMPT"] == "0"
        assert "PIP_EXTRA_INDEX_URL" not in call.env

    def test_offers_the_source_package_index_ahead_of_the_callers(self) -> None:
        installer: PipxGitInstaller = installer_with(
            answers={("pipx", "install"): [ok()]},
            environ={"PIP_EXTRA_INDEX_URL": "https://pip.example/simple"},
        )
        source: PipxGitSource = PipxGitSource(
            repo_url=SOURCE.repo_url, subdirectory="", package_index_url="https://index.example/simple"
        )
        installer.install(source=source, ref="main")
        env: dict[str, str] = installer.runner.calls[0].env  # type: ignore[attr-defined]
        assert env["PIP_EXTRA_INDEX_URL"] == "https://index.example/simple https://pip.example/simple"
        assert env["UV_EXTRA_INDEX_URL"] == "https://index.example/simple"

    def test_raises_when_pipx_fails(self) -> None:
        installer: PipxGitInstaller = installer_with(answers={("pipx", "install"): [failed(returncode=1)]})
        with pytest.raises(subprocess.CalledProcessError):
            installer.install(source=SOURCE, ref="v0.1.0")


class TestWarnWhenLocalBinMissing:
    def _install_with_path(self, *, path: str) -> None:
        installer_with(answers={("pipx", "install"): [ok()]}, environ={"PATH": path}).install(
            source=SOURCE, ref="v0.1.0"
        )

    def test_silent_when_local_bin_on_path(self, capsys: pytest.CaptureFixture[str]) -> None:
        self._install_with_path(path=f"{Path.home() / '.local' / 'bin'}:/usr/bin:/bin")
        assert capsys.readouterr().err == ""

    def test_warns_when_local_bin_missing(self, capsys: pytest.CaptureFixture[str]) -> None:
        self._install_with_path(path="/usr/bin:/bin:/usr/local/bin")
        err: str = capsys.readouterr().err
        assert "~/.local/bin is not on your PATH" in err
        assert "~/.zshrc" in err
        assert "pipx ensurepath" in err
