"""``slo install`` / ``slo verifier update`` from dispatch to the program boundary."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Callable

import pytest

from src.cli.install_methods import InstallMethods
from src.cli.pipx_git_install import PipxGitInstaller
from src.cli.typer_dispatch import TyperDispatch
from tests.cli.command_runner_stubs import (
    TAGS_V010,
    ScriptedAnswer,
    ScriptedCommandRunner,
    failed,
    ok,
    pipx_list_json,
)

NAME: str = "slo-python-verifier"
GO_NAME: str = "slo-golang-verifier"
GO_PROGRAMS: dict[str, str] = {"git": "/usr/bin/git", "go": "/usr/bin/go"}
GO_TAG: str = "abc\trefs/tags/v0.3.0\n"
REPO: str = "https://gitlab.com/slostack/slo-verifier.git"
TAGS_V020: str = TAGS_V010 + "def\trefs/tags/v0.2.0\n"
PIPX: dict[str, str] = {"pipx": "/stub/pipx"}
Command = Callable[..., int]


def installer_with(*, runner: ScriptedCommandRunner) -> PipxGitInstaller:
    """Real installer, scripted programs; PATH contains ~/.local/bin so no warning prints."""
    return PipxGitInstaller(runner=runner, environ={"PATH": str(Path.home() / ".local" / "bin")})


def methods_with(*, runner: ScriptedCommandRunner, prefix: Path) -> InstallMethods:
    """Real install methods over scripted programs; binaries live under prefix/bin."""
    return InstallMethods.with_prefix(installer=installer_with(runner=runner), prefix=prefix)


def listed(*, version: str | None) -> ScriptedAnswer:
    return ok(stdout=pipx_list_json(versions={} if version is None else {NAME: version}))


def scripted(
    *,
    tags: ScriptedAnswer | None = None,
    install: ScriptedAnswer | None = None,
    listing: list[ScriptedAnswer] | None = None,
    programs: dict[str, str] | None = None,
) -> ScriptedCommandRunner:
    return ScriptedCommandRunner(
        answers={
            ("git", "ls-remote"): [tags or ok(stdout=TAGS_V010)],
            ("pipx", "install"): [install or ok()],
            ("pipx", "list"): listing or [listed(version="0.1.0")],
        },
        programs=PIPX if programs is None else programs,
    )


INSTALL: tuple[str, Command] = (
    "slo install",
    lambda *, name, methods: TyperDispatch.install_verifier(name=name, methods=methods),
)
NAMED_UPDATE: tuple[str, Command] = (
    "slo verifier update",
    lambda *, name, methods: TyperDispatch.update_verifiers(name=name, methods=methods),
)
UPDATE_ALL: tuple[str, Command] = (
    "slo verifier update",
    lambda *, name, methods: TyperDispatch.update_verifiers(name=None, methods=methods),
)


def test_install_runs_pipx_at_the_latest_tag_and_prints_the_version(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner: ScriptedCommandRunner = scripted()
    methods: InstallMethods = methods_with(runner=runner, prefix=tmp_path)

    assert TyperDispatch.install_verifier(name=NAME, methods=methods) == 0

    assert capsys.readouterr().out == f"{NAME} 0.1.0 installed\n"
    assert runner.journal == ["git ls-remote", "pipx install", "pipx list"]
    install = runner.commands(program="pipx", subcommand="install")[0]
    assert install.args == (
        "pipx",
        "install",
        "--force",
        "--python",
        methods.installer.pinned_python(),
        f"git+{REPO}@v0.1.0#subdirectory=python",
    )
    assert install.capture_output is False
    assert "PIP_EXTRA_INDEX_URL" not in install.env
    assert "UV_EXTRA_INDEX_URL" not in install.env


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (
            UPDATE_ALL,
            f"{NAME} updated: 0.1.0 -> 0.2.0\n{GO_NAME} skipped (not installed)\n"
            "slo-typescript-verifier skipped (not installed)\n",
        ),
        (NAMED_UPDATE, f"{NAME} updated: 0.1.0 -> 0.2.0\n"),
    ],
    ids=["all", "named"],
)
def test_update_reinstalls_the_installed_verifier_at_the_latest_tag(
    command: tuple[str, Command], expected: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner: ScriptedCommandRunner = scripted(
        tags=ok(stdout=TAGS_V020), listing=[listed(version="0.1.0"), listed(version="0.2.0")]
    )

    assert command[1](name=NAME, methods=methods_with(runner=runner, prefix=tmp_path)) == 0

    assert capsys.readouterr().out == expected
    requirement: str = runner.commands(program="pipx", subcommand="install")[0].args[-1]
    assert requirement.endswith("@v0.2.0#subdirectory=python")


def test_update_all_skips_verifiers_that_are_not_installed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner: ScriptedCommandRunner = scripted(listing=[listed(version=None)])

    assert (
        TyperDispatch.update_verifiers(name=None, methods=methods_with(runner=runner, prefix=tmp_path)) == 0
    )

    assert capsys.readouterr().out == (
        f"{NAME} skipped (not installed)\n{GO_NAME} skipped (not installed)\n"
        "slo-typescript-verifier skipped (not installed)\n"
    )
    assert runner.journal == ["pipx list"]


def test_named_update_of_a_verifier_that_is_not_installed_exits_1(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner: ScriptedCommandRunner = scripted(listing=[listed(version=None)])

    assert (
        TyperDispatch.update_verifiers(name=NAME, methods=methods_with(runner=runner, prefix=tmp_path)) == 1
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"slo verifier update: {NAME} is not installed; run: slo install {NAME}\n"
    assert runner.journal == ["pipx list"]


@pytest.mark.parametrize("command", [INSTALL, UPDATE_ALL], ids=["install", "update-all"])
def test_missing_pipx_exits_1_naming_pipx_before_any_command(
    command: tuple[str, Command], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner: ScriptedCommandRunner = scripted(programs={})

    assert command[1](name=NAME, methods=methods_with(runner=runner, prefix=tmp_path)) == 1

    assert capsys.readouterr().err == (
        f"{command[0]}: pipx is required but was not found on PATH; install pipx, then re-run this command\n"
    )
    assert runner.calls == []


@pytest.mark.parametrize("command", [INSTALL, NAMED_UPDATE], ids=["install", "update"])
def test_unknown_name_exits_1_listing_known_verifiers(
    command: tuple[str, Command], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner: ScriptedCommandRunner = scripted(programs={})

    assert command[1](name="slo-ruby-verifier", methods=methods_with(runner=runner, prefix=tmp_path)) == 1

    assert capsys.readouterr().err == (
        f"{command[0]}: unknown verifier 'slo-ruby-verifier'; "
        f"known verifiers: {NAME}, {GO_NAME}, slo-typescript-verifier\n"
    )
    assert runner.calls == []


def test_pipx_failure_exits_1_naming_the_failed_step(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner: ScriptedCommandRunner = scripted(install=failed(returncode=1))

    assert (
        TyperDispatch.install_verifier(name=NAME, methods=methods_with(runner=runner, prefix=tmp_path)) == 1
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"slo install: could not install {NAME}: 'pipx install' exited with code 1\n"
    assert runner.journal == ["git ls-remote", "pipx install"]


def test_repository_without_release_tags_exits_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runner: ScriptedCommandRunner = scripted(tags=ok())

    assert (
        TyperDispatch.install_verifier(name=NAME, methods=methods_with(runner=runner, prefix=tmp_path)) == 1
    )

    assert capsys.readouterr().err == (
        f"slo install: could not install {NAME}: no vX.Y.Z release tags found on {REPO}\n"
    )
    assert runner.journal == ["git ls-remote"]


def test_unreadable_pipx_state_exits_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runner: ScriptedCommandRunner = scripted(listing=[failed(returncode=1)])

    assert (
        TyperDispatch.update_verifiers(name=None, methods=methods_with(runner=runner, prefix=tmp_path)) == 1
    )

    assert capsys.readouterr().err == (
        f"slo verifier update: could not install {NAME}: 'pipx list' exited with code 1\n"
    )


def test_missing_git_exits_1_naming_git(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runner: ScriptedCommandRunner = scripted(tags=FileNotFoundError(2, "No such file or directory", "git"))

    assert (
        TyperDispatch.install_verifier(name=NAME, methods=methods_with(runner=runner, prefix=tmp_path)) == 1
    )

    assert capsys.readouterr().err == (
        f"slo install: could not install {NAME}: could not start 'git': No such file or directory\n"
    )
    assert runner.journal == ["git ls-remote"]


@pytest.mark.parametrize(
    ("runner", "reason"),
    [
        (
            scripted(tags=subprocess.TimeoutExpired(cmd=["git", "ls-remote", REPO], timeout=30)),
            "'git ls-remote' timed out after 30 s",
        ),
        (scripted(listing=[ok(stdout="not json")]), "pipx list --json returned unreadable output"),
        (scripted(listing=[listed(version=None)]), "pipx does not list it after a successful install"),
    ],
    ids=["timeout", "unreadable-list", "not-listed"],
)
def test_failed_install_step_exits_1_with_its_reason(
    runner: ScriptedCommandRunner, reason: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        TyperDispatch.install_verifier(name=NAME, methods=methods_with(runner=runner, prefix=tmp_path)) == 1
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"slo install: could not install {NAME}: {reason}\n"


def test_install_golang_verifier_prints_the_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    binary: Path = tmp_path / "bin" / GO_NAME
    binary.parent.mkdir()
    binary.touch()
    runner: ScriptedCommandRunner = ScriptedCommandRunner(
        answers={
            ("git", "ls-remote"): [ok(stdout=GO_TAG)],
            ("git", "clone"): [ok()],
            ("go", "-C"): [ok()],
            (str(binary), "--version"): [ok(stdout=f"{GO_NAME} 0.3.0\n")],
        },
        programs=GO_PROGRAMS,
    )
    assert (
        TyperDispatch.install_verifier(name=GO_NAME, methods=methods_with(runner=runner, prefix=tmp_path))
        == 0
    )
    assert capsys.readouterr().out == f"{GO_NAME} 0.3.0 installed\n"
    assert runner.journal == ["git ls-remote", "git clone", "go -C", f"{binary} --version"]


@pytest.mark.parametrize(("programs", "missing"), [({"git": "/usr/bin/git"}, "go"), ({}, "git")])
def test_install_golang_verifier_without_go_exits_1(
    programs: dict[str, str], missing: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner: ScriptedCommandRunner = ScriptedCommandRunner(answers={}, programs=programs)
    assert (
        TyperDispatch.install_verifier(name=GO_NAME, methods=methods_with(runner=runner, prefix=tmp_path))
        == 1
    )
    assert (
        capsys.readouterr().err
        == f"slo install: {missing} is required but was not found on PATH; install {missing}, then re-run this command\n"
    )
    assert runner.calls == []


@pytest.mark.parametrize(
    ("clone", "build", "present", "reason"),
    [
        (failed(returncode=128), ok(), False, "'git clone' exited with code 128"),
        (ok(), failed(returncode=1), False, "'go -C' exited with code 1"),
        (ok(), ok(), True, f"{GO_NAME} --version returned unreadable output"),
        (ok(), ok(), False, "the binary is missing after a successful install"),
    ],
)
def test_failed_golang_install_step_exits_1_with_its_reason(
    clone: ScriptedAnswer,
    build: ScriptedAnswer,
    present: bool,
    reason: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    binary: Path = tmp_path / "bin" / GO_NAME
    if present:
        binary.parent.mkdir()
        binary.touch()
    runner: ScriptedCommandRunner = ScriptedCommandRunner(
        answers={
            ("git", "ls-remote"): [ok(stdout=GO_TAG)],
            ("git", "clone"): [clone],
            ("go", "-C"): [build],
            (str(binary), "--version"): [ok(stdout="hello\n")],
        },
        programs=GO_PROGRAMS,
    )
    assert (
        TyperDispatch.install_verifier(name=GO_NAME, methods=methods_with(runner=runner, prefix=tmp_path))
        == 1
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"slo install: could not install {GO_NAME}: {reason}\n"


def test_named_update_of_golang_verifier_reinstalls_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    binary: Path = tmp_path / "bin" / GO_NAME
    binary.parent.mkdir()
    binary.touch()
    runner: ScriptedCommandRunner = ScriptedCommandRunner(
        answers={
            ("git", "ls-remote"): [ok(stdout="abc\trefs/tags/v0.4.0\n")],
            ("git", "clone"): [ok()],
            ("go", "-C"): [ok()],
            (str(binary), "--version"): [ok(stdout=f"{GO_NAME} 0.3.0\n"), ok(stdout=f"{GO_NAME} 0.4.0\n")],
        },
        programs=GO_PROGRAMS,
    )
    assert (
        TyperDispatch.update_verifiers(name=GO_NAME, methods=methods_with(runner=runner, prefix=tmp_path))
        == 0
    )
    assert capsys.readouterr().out == f"{GO_NAME} updated: 0.3.0 -> 0.4.0\n"
    assert runner.journal == [
        f"{binary} --version",
        "git ls-remote",
        "git clone",
        "go -C",
        f"{binary} --version",
    ]


def test_named_update_of_missing_golang_verifier_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner: ScriptedCommandRunner = ScriptedCommandRunner(answers={}, programs={})
    assert (
        TyperDispatch.update_verifiers(name=GO_NAME, methods=methods_with(runner=runner, prefix=tmp_path))
        == 1
    )
    assert (
        capsys.readouterr().err
        == f"slo verifier update: {GO_NAME} is not installed; run: slo install {GO_NAME}\n"
    )
    assert runner.calls == []
