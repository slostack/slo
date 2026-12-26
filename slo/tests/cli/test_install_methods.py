"""Verifier install methods at the program boundary."""

import os
import subprocess
from pathlib import Path

import pytest

from src.cli.install_methods import (
    GitGoMethod,
    InstallMethods,
    InstallStepError,
    PipxGitMethod,
    ReleaseBuild,
)
from src.cli.pipx_git_install import (
    CompletedCommand,
    PipxGitInstaller,
    PrerequisiteMissingError,
    SubprocessCommandRunner,
)
from src.cli.typer_dispatch import TyperDispatch
from src.cli.verifier_registry import GOLANG_VERIFIER, PYTHON_VERIFIER, VERIFIER_REPO_URL
from tests.cli.command_runner_stubs import ScriptedCommandRunner, failed, ok
from tests.cli.test_verifier_commands import REPO, TAGS_V020, installer_with, listed, methods_with, scripted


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


TYPESCRIPT: str = "slo-typescript-verifier"
PACKED: str = '[{"id": "slo-typescript-verifier@0.3.0", "filename": "slo-typescript-verifier-0.3.0.tgz"}]'
LISTED_030: str = (
    '{"name": "lib", "dependencies": {"slo-typescript-verifier": {"version": "0.3.0", "overridden": false}}}'
)
PROGRAMS: dict[str, str] = {tool: f"/stub/{tool}" for tool in ("git", "node", "npm")}
ANSWERS: dict[tuple[str, str], list[CompletedCommand]] = {
    ("node", "--version"): [ok(stdout="v22.12.0\n")],
    ("git", "ls-remote"): [ok(stdout="abc\trefs/tags/v0.3.0\n")],
    ("git", "clone"): [ok()],
    ("npm", "ci"): [ok()],
    ("npm", "run"): [ok()],
    ("npm", "pack"): [ok(stdout=PACKED)],
    ("npm", "install"): [ok()],
    ("npm", "ls"): [ok(stdout=LISTED_030)],
}


def test_install_runs_clone_build_pack_install_in_order(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner: ScriptedCommandRunner = ScriptedCommandRunner(answers=ANSWERS, programs=PROGRAMS)
    methods: InstallMethods = methods_with(runner=runner, prefix=tmp_path)
    assert TyperDispatch.install_verifier(name=TYPESCRIPT, methods=methods) == 0
    assert capsys.readouterr() == (f"{TYPESCRIPT} 0.3.0 installed\n", "")
    source: str = runner.calls[2].args[-1]
    package: str = f"{source}/typescript"
    tarball: str = f"{package}/slo-typescript-verifier-0.3.0.tgz"
    assert [call.args for call in runner.calls] == [
        ("node", "--version"),
        ("git", "ls-remote", "--tags", "--refs", REPO),
        (
            "git",
            "clone",
            "-c",
            "advice.detachedHead=false",
            "--quiet",
            "--depth",
            "1",
            "--branch",
            "v0.3.0",
            REPO,
            source,
        ),
        ("npm", "ci", "--ignore-scripts", "--prefix", package),
        ("npm", "run", "build", "--prefix", package),
        ("npm", "pack", package, "--json", "--pack-destination", package),
        ("npm", "install", "--global", "--prefix", str(tmp_path), "--ignore-scripts", tarball),
        ("npm", "ls", "--global", "--prefix", str(tmp_path), "--json", "--depth=0"),
    ]
    assert runner.calls[2].env["GIT_TERMINAL_PROMPT"] == "0"
    assert not Path(source).parent.exists()


@pytest.mark.parametrize("missing", ["git", "node", "npm"])
def test_install_names_npm_when_missing(
    missing: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    programs = PROGRAMS.copy()
    del programs[missing]
    runner: ScriptedCommandRunner = ScriptedCommandRunner(answers={}, programs=programs)
    methods: InstallMethods = methods_with(runner=runner, prefix=tmp_path)
    assert TyperDispatch.install_verifier(name=TYPESCRIPT, methods=methods) == 1
    assert capsys.readouterr().err == (
        f"slo install: {missing} is required but was not found on PATH; install {missing}, then re-run this command\n"
    )
    assert runner.calls == []


def test_install_removes_the_clone_when_build_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner: ScriptedCommandRunner = ScriptedCommandRunner(
        answers={**ANSWERS, ("npm", "run"): [failed(returncode=1)]}, programs=PROGRAMS
    )
    methods: InstallMethods = methods_with(runner=runner, prefix=tmp_path)
    assert TyperDispatch.install_verifier(name=TYPESCRIPT, methods=methods) == 1
    assert (
        capsys.readouterr().err
        == f"slo install: could not install {TYPESCRIPT}: 'npm run' exited with code 1\n"
    )
    assert not Path(runner.calls[2].args[-1]).parent.exists()
    assert "npm pack" not in runner.journal


def test_install_rejects_old_node(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runner: ScriptedCommandRunner = ScriptedCommandRunner(
        answers={("node", "--version"): [ok(stdout="v18.19.1\n")]}, programs=PROGRAMS
    )
    methods: InstallMethods = methods_with(runner=runner, prefix=tmp_path)
    assert TyperDispatch.install_verifier(name=TYPESCRIPT, methods=methods) == 1
    assert capsys.readouterr().err == (
        f"slo install: could not install {TYPESCRIPT}: Node.js 22.12 or newer is required; found v18.19.1\n"
    )
    assert runner.journal == ["node --version"]


def test_update_treats_an_npm_ls_error_as_not_installed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner: ScriptedCommandRunner = ScriptedCommandRunner(
        programs={"pipx": "/stub/pipx", "npm": "/stub/npm"},
        answers={
            ("pipx", "list"): [listed(version=None)],
            ("npm", "ls"): [CompletedCommand(returncode=254, stdout='{"error": {}}')],
        },
    )
    methods: InstallMethods = methods_with(runner=runner, prefix=tmp_path)
    assert TyperDispatch.update_verifiers(name=None, methods=methods) == 0
    assert capsys.readouterr().out == (
        "slo-python-verifier skipped (not installed)\nslo-golang-verifier skipped (not installed)\n"
        f"{TYPESCRIPT} skipped (not installed)\n"
    )
    assert runner.journal == ["pipx list", "npm ls"]


def test_update_skips_typescript_when_npm_is_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner: ScriptedCommandRunner = scripted(
        tags=ok(stdout=TAGS_V020), listing=[listed(version="0.1.0"), listed(version="0.2.0")]
    )
    methods: InstallMethods = methods_with(runner=runner, prefix=tmp_path)
    assert TyperDispatch.update_verifiers(name=None, methods=methods) == 0
    assert capsys.readouterr().out == (
        "slo-python-verifier updated: 0.1.0 -> 0.2.0\nslo-golang-verifier skipped (not installed)\n"
        f"{TYPESCRIPT} skipped (not installed)\n"
    )
    assert runner.journal == ["pipx list", "git ls-remote", "pipx install", "pipx list"]


@pytest.mark.parametrize(
    ("step", "answer", "reason"),
    [
        (("npm", "ci"), failed(returncode=1), "'npm ci' exited with code 1"),
        (("npm", "pack"), ok(stdout="not json"), "npm pack --json returned unreadable output"),
        (("npm", "ls"), ok(stdout="not json"), "npm ls --global --json returned unreadable output"),
        (("npm", "ls"), ok(stdout='{"dependencies": {}}'), "npm does not list it after a successful install"),
        (("git", "ls-remote"), ok(), f"no vX.Y.Z release tags found on {REPO}"),
    ],
)
def test_failed_typescript_install_step_exits_1_with_its_reason(
    step: tuple[str, str],
    answer: CompletedCommand,
    reason: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner: ScriptedCommandRunner = ScriptedCommandRunner(
        answers={**ANSWERS, step: [answer]}, programs=PROGRAMS
    )
    methods: InstallMethods = methods_with(runner=runner, prefix=tmp_path)
    assert TyperDispatch.install_verifier(name=TYPESCRIPT, methods=methods) == 1
    assert capsys.readouterr() == ("", f"slo install: could not install {TYPESCRIPT}: {reason}\n")


@pytest.mark.parametrize("version", ["0.3.0", "0.4.0"])
def test_named_typescript_update_works_without_pipx(
    version: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner: ScriptedCommandRunner = ScriptedCommandRunner(
        programs=PROGRAMS,
        answers={
            **ANSWERS,
            ("git", "ls-remote"): [ok(stdout=f"abc\trefs/tags/v{version}\n")],
            ("npm", "ls"): [ok(stdout=LISTED_030), ok(stdout=LISTED_030.replace("0.3.0", version))],
        },
    )
    methods: InstallMethods = methods_with(runner=runner, prefix=tmp_path)
    assert TyperDispatch.update_verifiers(name=TYPESCRIPT, methods=methods) == 0
    assert capsys.readouterr().out == f"{TYPESCRIPT} updated: 0.3.0 -> {version}\n"
    assert all(call.args[0] != "pipx" for call in runner.calls)
    assert "npm install" in runner.journal


def test_named_typescript_update_requires_an_installed_copy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner: ScriptedCommandRunner = ScriptedCommandRunner(
        answers={("npm", "ls"): [ok(stdout="{}")]}, programs=PROGRAMS
    )
    methods: InstallMethods = methods_with(runner=runner, prefix=tmp_path)
    assert TyperDispatch.update_verifiers(name=TYPESCRIPT, methods=methods) == 1
    assert capsys.readouterr().err == (
        f"slo verifier update: {TYPESCRIPT} is not installed; run: slo install {TYPESCRIPT}\n"
    )
    assert runner.journal == ["npm ls"]
