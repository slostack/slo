"""Unit tests for ``src.cli.update`` — the pipx-VCS self-updater.

The ``Updater`` reinstalls slo via ``pipx install --force
"git+<url>@<ref>#subdirectory=slo"``, mirroring ``install.sh``. ``Updater`` tests
script a ``CommandRunner`` and shell-default tests patch ``subprocess.run``, so no
real git, pipx or network is touched. They assert on the exact ref resolution, requirement spec,
auth-URL injection, interpreter resolution, and uv-backend fallback.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Generator, Optional
from unittest.mock import patch

import pytest

from src.cli.pipx_git_install import PipxGitInstaller
from src.cli.update import ShellEnvironmentDefaults, Updater, main
from tests.cli.command_runner_stubs import ScriptedAnswer, ScriptedCommandRunner, failed, ok

INSTALL_SH: Path = Path(__file__).resolve().parents[2] / "install.sh"
BASH: str = shutil.which("bash") or "/bin/bash"
SLO_VARS: tuple[str, ...] = ("SLO_HOME", "SLO_SKILLS_DIR", "SLO_KB_DIR", "KB_DIR")


def _completed(*, stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    """Build a ``CompletedProcess`` stand-in for a patched ``subprocess.run``."""
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


def _installer(*, runner: ScriptedCommandRunner) -> PipxGitInstaller:
    """Real installer over scripted programs, reading the live environment."""
    return PipxGitInstaller(runner=runner, environ=os.environ)


def _runner(
    *, tags: str = "", install: ScriptedAnswer | None = None, journal: list[str] | None = None
) -> ScriptedCommandRunner:
    return ScriptedCommandRunner(
        answers={("git", "ls-remote"): [ok(stdout=tags)], ("pipx", "install"): [install or ok()]},
        programs={},
        journal=journal,
    )


class TestPipxSpec:
    """``_pipx_spec`` targets the slo/ subdirectory at the given ref."""

    def test_spec_ignores_legacy_repository_credentials(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SLO_USERNAME", "legacy-user")
        monkeypatch.setenv("SLO_TOKEN", "legacy-token")
        monkeypatch.setenv("SLO_DEPLOY_TOKEN_USERNAME", "deploy-user")
        monkeypatch.setenv("SLO_DEPLOY_TOKEN", "deploy-token")
        monkeypatch.setenv("SLO_INSTALL_TOKEN", "pat-token")
        spec = Updater._pipx_spec(ref="v0.3.2")
        assert spec == "git+https://gitlab.com/core-27/slo.git@v0.3.2#subdirectory=slo"
        assert "legacy-token" not in spec
        assert "deploy-token" not in spec
        assert "pat-token" not in spec


class TestResolveLatestReleaseTag:
    """``resolve_latest_release_tag`` picks the highest vX.Y.Z from ls-remote."""

    _LS_REMOTE = (
        "abc\trefs/tags/v0.2.0\n"
        "def\trefs/tags/v0.10.1\n"  # numeric, not lexical, ordering
        "ghi\trefs/tags/v0.3.2\n"
        "jkl\trefs/tags/not-a-version\n"
        "mno\trefs/tags/v0.10.0\n"
    )

    def test_picks_highest_semver(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SLO_USERNAME", raising=False)
        monkeypatch.delenv("SLO_TOKEN", raising=False)
        runner: ScriptedCommandRunner = _runner(tags=self._LS_REMOTE)
        assert Updater.resolve_latest_release_tag(installer=_installer(runner=runner)) == "v0.10.1"
        # ls-remote invoked against the (clean) auth URL
        assert runner.calls[0].args[:3] == ("git", "ls-remote", "--tags")

    def test_v0300_beats_prior_release_numbering(self) -> None:
        """Select the corrected release numerically rather than aliasing v0.3.1."""
        tags: str = (
            "aaa\trefs/tags/v0.22.0\n"
            "bbb\trefs/tags/v0.3.1\n"
            "ccc\trefs/tags/v0.30.0\n"
            "ddd\trefs/tags/v0.30.0^{}\n"
        )
        assert (
            Updater.resolve_latest_release_tag(installer=_installer(runner=_runner(tags=tags))) == "v0.30.0"
        )

    def test_no_version_tags_exits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SLO_USERNAME", raising=False)
        monkeypatch.delenv("SLO_TOKEN", raising=False)
        runner: ScriptedCommandRunner = _runner(tags="zzz\trefs/tags/nightly\n")
        with pytest.raises(SystemExit, match="slo update: no vX.Y.Z release tags found on"):
            Updater.resolve_latest_release_tag(installer=_installer(runner=runner))


class TestPackageIndexChoice:
    """``slo update`` offers the project package index to pipx."""

    def _pipx_environment(self) -> dict[str, str]:
        """Run the install step over a scripted runner and return the pipx environment."""
        runner: ScriptedCommandRunner = _runner()
        Updater._install_with_fallback(ref="main", installer=_installer(runner=runner))
        return runner.commands(program="pipx", subcommand="install")[0].env

    def test_resolves_dependencies_with_the_project_package_index(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # honker 0.5.0 on PyPI needs glibc 2.38; the project registry also has
        # the manylinux_2_28 build that Ubuntu 22.04 and Debian 12 can install.
        for name in ("SLO_PACKAGE_INDEX_URL", "PIP_EXTRA_INDEX_URL", "UV_EXTRA_INDEX_URL"):
            monkeypatch.delenv(name, raising=False)
        env = self._pipx_environment()
        assert env["PIP_EXTRA_INDEX_URL"] == Updater.PACKAGE_INDEX_URL
        assert env["UV_EXTRA_INDEX_URL"] == Updater.PACKAGE_INDEX_URL
        assert Updater.PACKAGE_INDEX_URL == "https://gitlab.com/api/v4/projects/83569454/packages/pypi/simple"

    def test_project_package_index_keeps_callers_extra_indexes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SLO_PACKAGE_INDEX_URL", raising=False)
        monkeypatch.setenv("PIP_EXTRA_INDEX_URL", "https://pip.example/simple")
        monkeypatch.setenv("UV_EXTRA_INDEX_URL", "https://uv.example/simple")
        env = self._pipx_environment()
        assert env["PIP_EXTRA_INDEX_URL"] == f"{Updater.PACKAGE_INDEX_URL} https://pip.example/simple"
        assert env["UV_EXTRA_INDEX_URL"] == f"{Updater.PACKAGE_INDEX_URL} https://uv.example/simple"

    def test_empty_package_index_override_installs_from_pypi_alone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SLO_PACKAGE_INDEX_URL", "")
        monkeypatch.delenv("PIP_EXTRA_INDEX_URL", raising=False)
        monkeypatch.delenv("UV_EXTRA_INDEX_URL", raising=False)
        env = self._pipx_environment()
        assert "PIP_EXTRA_INDEX_URL" not in env
        assert "UV_EXTRA_INDEX_URL" not in env


class TestInvoke:
    """``invoke`` resolves the right ref per mode and installs it."""

    @pytest.fixture(autouse=True)
    def _no_finalization_steps(self) -> Generator[None, None, None]:
        with (
            patch("src.cli.update.ShellEnvironmentDefaults.finalize_launcher"),
            patch("src.cli.update.ShellEnvironmentDefaults.ensure"),
        ):
            yield

    def _invoke(self, **kwargs: object) -> tuple[str, list[str]]:
        """Return the installed requirement and the programs run."""
        journal: list[str] = []
        runner: ScriptedCommandRunner = _runner(tags="a\trefs/tags/v9.9.9\n", journal=journal)
        Updater.invoke(installer=_installer(runner=runner), **kwargs)  # type: ignore[arg-type]
        return runner.commands(program="pipx", subcommand="install")[0].args[-1], journal

    def test_default_installs_latest_release(self) -> None:
        requirement, journal = self._invoke()
        assert requirement.endswith("@v9.9.9#subdirectory=slo")
        assert journal.count("git ls-remote") == 1

    def test_development_installs_main(self) -> None:
        requirement, journal = self._invoke(development=True)
        assert requirement.endswith("@main#subdirectory=slo")
        assert "git ls-remote" not in journal

    def test_explicit_ref_overrides_everything(self) -> None:
        requirement, journal = self._invoke(development=True, ref="abc123")
        assert requirement.endswith("@abc123#subdirectory=slo")
        assert "git ls-remote" not in journal


class TestMain:
    """``main`` maps argv to ``Updater.invoke`` kwargs."""

    @pytest.mark.parametrize(
        "argv, expected",
        [
            ([], {"development": False, "ref": None}),
            (["--development"], {"development": True, "ref": None}),
            (["--ref", "v1.2.3"], {"development": False, "ref": "v1.2.3"}),
        ],
    )
    def test_argv_maps_to_invoke(self, argv: list[str], expected: dict[str, Optional[str]]) -> None:
        with patch("src.cli.update.Updater.invoke") as invoke:
            assert main(argv) == 0
        invoke.assert_called_once_with(**expected)

    def test_development_and_ref_are_mutually_exclusive(self) -> None:
        with pytest.raises(SystemExit):
            main(["--development", "--ref", "v1.2.3"])


class TestUpdateLauncherFinalization:
    """Updates harden regenerated scripts before touching shell defaults."""

    def test_runs_launcher_finalizer_before_environment_defaults(self) -> None:
        """Successful pipx install sequences pipx, launcher finalizer, then environment defaults."""
        order: list[str] = []
        with (
            patch(
                "src.cli.update.ShellEnvironmentDefaults.finalize_launcher",
                side_effect=lambda: order.append("launcher"),
            ),
            patch(
                "src.cli.update.ShellEnvironmentDefaults.ensure",
                side_effect=lambda *, environ: order.append("environment"),
            ),
        ):
            Updater.invoke(ref="v9.9.9", installer=_installer(runner=_runner(journal=order)))

        assert order == ["pipx install", "launcher", "environment"]

    def test_launcher_failure_stops_before_environment_defaults(self) -> None:
        """Failed hardening leaves shell defaults untouched after a code reinstall."""
        with (
            patch(
                "src.cli.update.ShellEnvironmentDefaults.finalize_launcher",
                side_effect=SystemExit("launcher failed"),
            ),
            patch("src.cli.update.ShellEnvironmentDefaults.ensure") as ensure,
        ):
            with pytest.raises(SystemExit, match="launcher failed"):
                Updater.invoke(ref="v9.9.9", installer=_installer(runner=_runner()))
        ensure.assert_not_called()


class TestInvokeEnsuresEnvironmentDefaults:
    """Every update mode sets missing environment defaults, and only after pipx succeeds."""

    @pytest.mark.parametrize(
        "kwargs",
        [{}, {"development": True}, {"ref": "feature-x"}],
        ids=["release", "development", "ref"],
    )
    def test_runs_after_a_successful_install(self, kwargs: dict[str, object]) -> None:
        order: list[str] = []
        runner: ScriptedCommandRunner = _runner(tags="a\trefs/tags/v9.9.9\n", journal=order)
        with (
            patch(
                "src.cli.update.ShellEnvironmentDefaults.finalize_launcher",
                side_effect=lambda: order.append("launcher"),
            ),
            patch(
                "src.cli.update.ShellEnvironmentDefaults.ensure",
                side_effect=lambda *, environ: order.append("environment"),
            ) as ensure,
        ):
            Updater.invoke(installer=_installer(runner=runner), **kwargs)  # type: ignore[arg-type]
        assert [step for step in order if step != "git ls-remote"] == [
            "pipx install",
            "launcher",
            "environment",
        ]
        assert ensure.call_args.kwargs["environ"] is os.environ

    def test_is_skipped_when_pipx_fails(self) -> None:
        with (
            patch("src.cli.update.ShellEnvironmentDefaults.finalize_launcher") as launcher,
            patch("src.cli.update.ShellEnvironmentDefaults.ensure") as ensure,
        ):
            with pytest.raises(subprocess.CalledProcessError):
                Updater.invoke(
                    ref="v9.9.9", installer=_installer(runner=_runner(install=failed(returncode=1)))
                )
        launcher.assert_not_called()
        ensure.assert_not_called()


class TestMissingEnvironmentDefaults:
    """``missing`` decides by existence; ``KB_DIR`` stands in for ``SLO_KB_DIR``."""

    def test_all_missing(self) -> None:
        assert ShellEnvironmentDefaults.missing(environ={}) == ["SLO_HOME", "SLO_SKILLS_DIR", "SLO_KB_DIR"]

    def test_kb_dir_counts_as_slo_kb_dir(self) -> None:
        environ: dict[str, str] = {"SLO_HOME": "/h", "SLO_SKILLS_DIR": "/s", "KB_DIR": "/k"}
        assert ShellEnvironmentDefaults.missing(environ=environ) == []

    def test_set_but_empty_counts_as_present(self) -> None:
        environ: dict[str, str] = {"SLO_HOME": "", "SLO_SKILLS_DIR": "", "SLO_KB_DIR": ""}
        assert ShellEnvironmentDefaults.missing(environ=environ) == []

    def test_reports_only_what_is_missing(self) -> None:
        assert ShellEnvironmentDefaults.missing(environ={"SLO_HOME": "/h", "SLO_KB_DIR": "/k"}) == [
            "SLO_SKILLS_DIR"
        ]


class TestInstalledLocation:
    """``installed_location`` reads pip metadata exactly like install.sh."""

    def test_returns_the_single_location(self) -> None:
        with patch("subprocess.run", return_value=_completed(stdout="Name: slo\nLocation: /pkgs/site\n")):
            assert ShellEnvironmentDefaults.installed_location() == Path("/pkgs/site")

    @pytest.mark.parametrize(
        "stdout",
        ["Name: slo\n", "Location: /a\nLocation: /b\n"],
        ids=["no-location", "ambiguous"],
    )
    def test_returns_none_when_metadata_is_unusable(self, stdout: str) -> None:
        with patch("subprocess.run", return_value=_completed(stdout=stdout)):
            assert ShellEnvironmentDefaults.installed_location() is None

    def test_returns_none_when_pipx_fails(self) -> None:
        with patch("subprocess.run", side_effect=subprocess.CalledProcessError(1, ["pipx"])):
            assert ShellEnvironmentDefaults.installed_location() is None

    def test_returns_none_when_pipx_is_absent(self) -> None:
        with patch("subprocess.run", side_effect=FileNotFoundError("pipx")):
            assert ShellEnvironmentDefaults.installed_location() is None


def _package_location(root: Path, *, with_installer: bool = True) -> Path:
    """Create a fake installed package: ``skills/INDEX.md`` plus a real ``install.sh`` copy."""
    location: Path = root / "site packages"
    (location / "skills").mkdir(parents=True)
    (location / "skills" / "INDEX.md").write_text("# index\n")
    if with_installer:
        shutil.copy(INSTALL_SH, location / "install.sh")
    return location


class TestLauncherFinalizer:
    """``finalize_launcher`` only delegates to the installed shell writer."""

    def test_uses_regular_installed_finalizer_with_exact_argv(self, tmp_path: Path) -> None:
        """The updater invokes the packaged launcher-only mode through Bash."""
        location: Path = _package_location(tmp_path)
        with (
            patch.object(ShellEnvironmentDefaults, "installed_location", return_value=location),
            patch("src.cli.update.shutil.which", return_value="/verified/bash"),
            patch("src.cli.update.subprocess.run", return_value=_completed()) as run,
        ):
            ShellEnvironmentDefaults.finalize_launcher()

        assert run.call_args.args[0] == [
            "/verified/bash",
            str(location / "install.sh"),
            "--finalize-launcher",
        ]
        assert run.call_args.kwargs == {"check": True}

    @pytest.mark.parametrize("kind", ["missing", "symlink"])
    def test_refuses_missing_or_symlinked_installer_with_recovery_guidance(
        self, tmp_path: Path, kind: str
    ) -> None:
        """Location artifacts that cannot be trusted stop before a subprocess is spawned."""
        location: Path = _package_location(tmp_path, with_installer=kind != "missing")
        installer: Path = location / "install.sh"
        if kind == "symlink":
            target: Path = tmp_path / "external-installer"
            target.write_text("#!/bin/sh\\n")
            installer.unlink()
            installer.symlink_to(target)
        with (
            patch.object(ShellEnvironmentDefaults, "installed_location", return_value=location),
            patch("src.cli.update.subprocess.run") as run,
        ):
            with pytest.raises(SystemExit) as raised:
                ShellEnvironmentDefaults.finalize_launcher()
        assert "launcher was not finalized" in str(raised.value)
        assert "matching tagged public installer" in str(raised.value)
        run.assert_not_called()

    def test_missing_location_includes_recovery_guidance(self) -> None:
        """Missing metadata is an updated-but-unfinalized failure, not a fallback guess."""
        with patch.object(ShellEnvironmentDefaults, "installed_location", return_value=None):
            with pytest.raises(SystemExit) as raised:
                ShellEnvironmentDefaults.finalize_launcher()
        assert "launcher was not finalized" in str(raised.value)
        assert "matching tagged public installer" in str(raised.value)

    @pytest.mark.parametrize(
        "error", [OSError("bash unavailable"), subprocess.CalledProcessError(1, ["bash"])]
    )
    def test_subprocess_failure_includes_recovery_guidance(
        self, tmp_path: Path, error: BaseException
    ) -> None:
        """The launcher failure boundary retains an actionable supported-repair instruction."""
        location: Path = _package_location(tmp_path)
        with (
            patch.object(ShellEnvironmentDefaults, "installed_location", return_value=location),
            patch("src.cli.update.subprocess.run", side_effect=error),
        ):
            with pytest.raises(SystemExit) as raised:
                ShellEnvironmentDefaults.finalize_launcher()
        assert "launcher was not finalized" in str(raised.value)
        assert "matching tagged public installer" in str(raised.value)


class TestEnsureDecisions:
    """``ensure`` runs the installer step only when a variable is missing, and fails loudly."""

    def test_all_present_runs_nothing_and_says_so(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        location: Path = _package_location(tmp_path)
        environ: dict[str, str] = {
            "SLO_HOME": "/h",
            "SLO_SKILLS_DIR": str(location / "skills"),
            "SLO_KB_DIR": "/k",
        }
        with (
            patch.object(ShellEnvironmentDefaults, "installed_location", return_value=location),
            patch("subprocess.run") as run,
        ):
            ShellEnvironmentDefaults.ensure(environ=environ)
        run.assert_not_called()
        err: str = capsys.readouterr().err
        assert "already set" in err
        assert "SLO_SKILLS_DIR" not in err.split("already set")[1]

    def test_missing_runs_the_installed_finalize_step(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        location: Path = _package_location(tmp_path)
        with (
            patch.object(ShellEnvironmentDefaults, "installed_location", return_value=location),
            patch("subprocess.run", return_value=_completed()) as run,
        ):
            ShellEnvironmentDefaults.ensure(environ={"SLO_HOME": "/h"})
        command: list[str] = run.call_args.args[0]
        assert command[1:] == [str(location / "install.sh"), "--finalize-environment"]
        assert os.path.basename(command[0]) == "bash"
        assert run.call_args.kwargs["check"] is True
        assert "SLO_SKILLS_DIR, SLO_KB_DIR" in capsys.readouterr().err

    def test_missing_without_a_locatable_package_exits_non_zero(self) -> None:
        with patch.object(ShellEnvironmentDefaults, "installed_location", return_value=None):
            with pytest.raises(SystemExit) as raised:
                ShellEnvironmentDefaults.ensure(environ={})
        assert "slo was updated" in str(raised.value)
        assert "install.sh" in str(raised.value)

    def test_missing_installer_copy_exits_non_zero(self, tmp_path: Path) -> None:
        location: Path = _package_location(tmp_path, with_installer=False)
        with patch.object(ShellEnvironmentDefaults, "installed_location", return_value=location):
            with pytest.raises(SystemExit) as raised:
                ShellEnvironmentDefaults.ensure(environ={})
        assert "install.sh" in str(raised.value)

    def test_finalize_failure_exits_non_zero(self, tmp_path: Path) -> None:
        location: Path = _package_location(tmp_path)
        with (
            patch.object(ShellEnvironmentDefaults, "installed_location", return_value=location),
            patch("subprocess.run", side_effect=subprocess.CalledProcessError(1, ["bash"])),
        ):
            with pytest.raises(SystemExit) as raised:
                ShellEnvironmentDefaults.ensure(environ={})
        assert "slo was updated" in str(raised.value)


class TestStaleSkillsDirWarning:
    """An existing ``SLO_SKILLS_DIR`` is never rewritten, but a wrong one is reported."""

    def _ensure(self, *, skills_dir: Path, location: Path | None) -> str:
        environ: dict[str, str] = {"SLO_HOME": "/h", "SLO_SKILLS_DIR": str(skills_dir), "SLO_KB_DIR": "/k"}
        with (
            patch.object(ShellEnvironmentDefaults, "installed_location", return_value=location),
            patch("subprocess.run") as run,
        ):
            ShellEnvironmentDefaults.ensure(environ=environ)
        run.assert_not_called()
        return self._capsys.readouterr().err

    @pytest.fixture(autouse=True)
    def _capture(self, capsys: pytest.CaptureFixture[str]) -> None:
        self._capsys = capsys

    def test_matching_path_is_quiet(self, tmp_path: Path) -> None:
        location: Path = _package_location(tmp_path)
        assert "warning" not in self._ensure(skills_dir=location / "skills", location=location)

    def test_path_without_index_is_a_warning(self, tmp_path: Path) -> None:
        location: Path = _package_location(tmp_path)
        err: str = self._ensure(skills_dir=tmp_path / "gone", location=location)
        assert "warning" in err
        assert "INDEX.md" in err
        assert str(location / "skills") in err

    def test_different_valid_path_is_a_note(self, tmp_path: Path) -> None:
        location: Path = _package_location(tmp_path)
        custom: Path = tmp_path / "dev checkout" / "skills"
        custom.mkdir(parents=True)
        (custom / "INDEX.md").write_text("# index\n")
        err: str = self._ensure(skills_dir=custom, location=location)
        assert "warning" not in err
        assert str(custom) in err
        assert str(location / "skills") in err


class TestEnsureEndToEnd:
    """Real bash runs the real install.sh copy against an isolated HOME and a fake pipx."""

    @pytest.fixture
    def isolated(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
        home: Path = tmp_path / "home with ' quote"
        home.mkdir()
        location: Path = _package_location(tmp_path)
        bin_dir: Path = tmp_path / "bin"
        bin_dir.mkdir()
        pipx: Path = bin_dir / "pipx"
        pipx.write_text(
            "#!/bin/sh\n"
            'if [ "$*" = "runpip slo show slo" ]; then\n'
            '  echo "Name: slo"\n'
            f'  echo "Location: {location}"\n'
            "  exit 0\n"
            "fi\n"
            "exit 1\n"
        )
        pipx.chmod(0o755)
        # The installer invokes the verified system chmod and mv binaries only
        # for paths beneath ``tmp_path``. Do not add command shims here: fake
        # tools must stay inside a test-local PATH prefix and this test does not
        # need to intercept either command.
        mktemp: Path = bin_dir / "mktemp"
        mktemp.write_text(
            "#!/bin/sh\n"
            "path=$(printf '%s' \"$1\" | sed 's/XXXXXX/fixture/')\n"
            'touch "$path" && printf \'%s\\n\' "$path"\n'
        )
        mktemp.chmod(0o755)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        for name in SLO_VARS:
            monkeypatch.delenv(name, raising=False)
        return home, location

    def _login_shell_values(self, *, home: Path) -> list[str]:
        result = subprocess.run(
            [BASH, "--login", "-c", 'printf "%s\n%s\n%s\n" "$SLO_HOME" "$SLO_SKILLS_DIR" "$SLO_KB_DIR"'],
            env={"HOME": str(home), "PATH": os.environ["PATH"], "TERM": "dumb"},
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.splitlines()

    def test_missing_variables_are_persisted_for_new_shells(self, isolated: tuple[Path, Path]) -> None:
        home, location = isolated
        ShellEnvironmentDefaults.ensure(environ=os.environ)
        assert (home / ".slo" / "shell" / "environment.sh").is_file()
        for profile in (".bash_profile", ".bashrc", ".zshenv", ".profile"):
            assert "slo managed environment" in (home / profile).read_text(), profile
        assert self._login_shell_values(home=home) == [
            f"{home}/.slo",
            os.path.realpath(location / "skills"),
            f"{home}/.slo/KnowledgeBase/KB",
        ]
        assert not (home / ".slo" / "KnowledgeBase").exists()

    def test_all_present_leaves_home_untouched(
        self, isolated: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home, location = isolated
        (home / ".bashrc").write_text("# user bashrc\n")
        monkeypatch.setenv("SLO_HOME", str(home / ".slo"))
        monkeypatch.setenv("SLO_SKILLS_DIR", str(location / "skills"))
        monkeypatch.setenv("KB_DIR", str(home / "kb"))
        ShellEnvironmentDefaults.ensure(environ=os.environ)
        assert sorted(p.name for p in home.iterdir()) == [".bashrc"]
        assert (home / ".bashrc").read_text() == "# user bashrc\n"

    def test_rerun_is_idempotent(self, isolated: tuple[Path, Path]) -> None:
        home, _ = isolated
        ShellEnvironmentDefaults.ensure(environ=os.environ)
        snapshot: dict[str, bytes] = {p.name: p.read_bytes() for p in home.iterdir() if p.is_file()}
        ShellEnvironmentDefaults.ensure(environ=os.environ)
        assert {p.name: p.read_bytes() for p in home.iterdir() if p.is_file()} == snapshot
