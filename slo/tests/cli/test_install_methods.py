"""Verifier install methods at the program boundary."""

import os
import subprocess
from pathlib import Path

import pytest

from src.cli.install_methods import GitGoMethod, InstallStepError, PipxGitMethod, ReleaseBuild
from src.cli.pipx_git_install import PipxGitInstaller, PrerequisiteMissingError, SubprocessCommandRunner
from src.cli.verifier_registry import GOLANG_VERIFIER, PYTHON_VERIFIER, VERIFIER_REPO_URL
from tests.cli.command_runner_stubs import ScriptedCommandRunner, failed, ok
from tests.cli.test_verifier_commands import installer_with


class TestPipxGitMethod:
    def test_installed_version_checks_pipx_first(self) -> None:
        runner: ScriptedCommandRunner = ScriptedCommandRunner(answers={}, programs={})
        method: PipxGitMethod = PipxGitMethod(installer=installer_with(runner=runner))
        with pytest.raises(PrerequisiteMissingError) as error:
            method.installed_version(entry=PYTHON_VERIFIER)
        assert error.value.program == "pipx"
        assert runner.calls == []


class TestReleaseBuild:
    def test_checkout_deletes_the_clone_when_the_body_fails(self) -> None:
        runner: ScriptedCommandRunner = ScriptedCommandRunner(answers={("git", "clone"): [ok()]}, programs={})
        build: ReleaseBuild = ReleaseBuild(installer=installer_with(runner=runner))
        with pytest.raises(RuntimeError, match="build failed"):
            with build.checkout(entry=PYTHON_VERIFIER, tag="v0.1.0") as package:
                source: Path = Path(runner.calls[0].args[-1])
                assert package == source / "python"
                assert source.parent.is_dir()
                raise RuntimeError("build failed")
        assert not source.parent.exists()


class TestGitGoMethod:
    def test_install_clones_the_tag_and_installs_into_bin_dir(self, tmp_path: Path) -> None:
        runner: ScriptedCommandRunner = ScriptedCommandRunner(
            answers={("git", "clone"): [ok()], ("go", "-C"): [ok()]},
            programs={"git": "/usr/bin/git", "go": "/usr/bin/go"},
        )
        method: GitGoMethod = GitGoMethod(
            build=ReleaseBuild(installer=installer_with(runner=runner)), prefix=tmp_path
        )
        method.install_release(entry=GOLANG_VERIFIER, tag="v0.3.0")
        clone, install = runner.calls
        source: Path = Path(clone.args[-1])
        assert source.name == "src"
        assert clone.args == (
            "git",
            "clone",
            "-c",
            "advice.detachedHead=false",
            "--quiet",
            "--depth",
            "1",
            "--branch",
            "v0.3.0",
            VERIFIER_REPO_URL,
            str(source),
        )
        assert clone.env["GIT_TERMINAL_PROMPT"] == "0"
        assert install.args == ("go", "-C", str(source / "golang"), "install", "./cmd/slo-golang-verifier")
        assert install.env == {**method.build.installer.environ, "GOBIN": str(tmp_path / "bin")}
        assert not source.parent.exists()

    def test_clone_is_deleted_when_go_install_fails(self, tmp_path: Path) -> None:
        runner: ScriptedCommandRunner = ScriptedCommandRunner(
            answers={("git", "clone"): [ok()], ("go", "-C"): [failed(returncode=1)]},
            programs={"git": "/usr/bin/git", "go": "/usr/bin/go"},
        )
        method: GitGoMethod = GitGoMethod(
            build=ReleaseBuild(installer=installer_with(runner=runner)), prefix=tmp_path
        )
        with pytest.raises(subprocess.CalledProcessError) as error:
            method.install_release(entry=GOLANG_VERIFIER, tag="v0.3.0")
        assert error.value.cmd[:2] == ["go", "-C"]
        assert not Path(runner.calls[0].args[-1]).parent.exists()

    def test_missing_go_names_go_before_any_command(self, tmp_path: Path) -> None:
        runner: ScriptedCommandRunner = ScriptedCommandRunner(answers={}, programs={"git": "/usr/bin/git"})
        method: GitGoMethod = GitGoMethod(
            build=ReleaseBuild(installer=installer_with(runner=runner)), prefix=tmp_path
        )
        with pytest.raises(PrerequisiteMissingError) as error:
            method.require_prerequisites()
        assert error.value.program == "go"
        assert runner.calls == []

    def test_installed_version_reads_the_binary(self, tmp_path: Path) -> None:
        installer: PipxGitInstaller = PipxGitInstaller(runner=SubprocessCommandRunner(), environ=os.environ)
        method: GitGoMethod = GitGoMethod(build=ReleaseBuild(installer=installer), prefix=tmp_path)
        assert method.installed_version(entry=GOLANG_VERIFIER) is None
        binary: Path = tmp_path / "bin" / "slo-golang-verifier"
        binary.parent.mkdir()
        binary.write_text('#!/bin/sh\necho "slo-golang-verifier 0.3.0"\n')
        binary.chmod(0o755)
        assert method.installed_version(entry=GOLANG_VERIFIER) == "0.3.0"
        binary.write_text("#!/bin/sh\necho hello\n")
        with pytest.raises(InstallStepError) as error:
            method.installed_version(entry=GOLANG_VERIFIER)
        assert str(error.value) == "slo-golang-verifier --version returned unreadable output"
