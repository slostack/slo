"""Verifier install methods at the program boundary."""

from pathlib import Path

import pytest

from src.cli.install_methods import PipxGitMethod, ReleaseBuild
from src.cli.pipx_git_install import PrerequisiteMissingError
from src.cli.verifier_registry import PYTHON_VERIFIER
from tests.cli.command_runner_stubs import ScriptedCommandRunner, ok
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
