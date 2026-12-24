"""Deterministic GitLab-outage contracts; no actual git or pipx processes run."""

from __future__ import annotations

import os
import subprocess
from unittest.mock import patch

import pytest

from src.cli.pipx_git_install import PipxGitInstaller
from src.cli.update import ShellEnvironmentDefaults, Updater
from tests.cli.command_runner_stubs import ScriptedAnswer, ScriptedCommandRunner, failed, ok


@pytest.fixture(autouse=True)
def clean_repository_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent host source overrides from affecting mirror contract tests."""
    monkeypatch.delenv(name="SLO_REPO_URL", raising=False)
    monkeypatch.delenv(name="SLO_REPO_FALLBACK_URL", raising=False)


def _installer(
    *, install: list[ScriptedAnswer] | None = None, remote: list[ScriptedAnswer] | None = None
) -> tuple[PipxGitInstaller, ScriptedCommandRunner]:
    """Real installer over scripted programs; an omitted key fails the test if run."""
    answers: dict[tuple[str, str], list[ScriptedAnswer]] = {}
    if install is not None:
        answers[("pipx", "install")] = install
    if remote is not None:
        answers[("git", "ls-remote")] = remote
    runner: ScriptedCommandRunner = ScriptedCommandRunner(answers=answers, programs={})
    return PipxGitInstaller(runner=runner, environ=os.environ), runner


def _installs(*, runner: ScriptedCommandRunner) -> list[str]:
    return [call.args[-1] for call in runner.commands(program="pipx", subcommand="install")]


def _remote_urls(*, runner: ScriptedCommandRunner) -> list[str]:
    return [call.args[-1] for call in runner.commands(program="git", subcommand="ls-remote")]


class TestMirrorUpdate:
    """Update retries have one source switch and preserve every ref selector."""

    @pytest.mark.parametrize("ref", ["main", "v1.2.3", "abc123"])
    def test_outage_retries_same_ref_and_finalizes_once(self, ref: str) -> None:
        """An inaccessible primary retries the mirror before any finalization."""
        installer, runner = _installer(
            install=[failed(returncode=128), ok()], remote=[failed(returncode=128)]
        )
        order: list[str] = []
        with (
            patch.object(
                ShellEnvironmentDefaults, "finalize_launcher", side_effect=lambda: order.append("launcher")
            ),
            patch.object(
                ShellEnvironmentDefaults, "ensure", side_effect=lambda **kwargs: order.append("environment")
            ),
        ):
            Updater.invoke(ref=ref, installer=installer)
        assert _installs(runner=runner) == [
            f"git+{Updater.REPO_URL}@{ref}#subdirectory=slo",
            f"git+{Updater.FALLBACK_REPO_URL}@{ref}#subdirectory=slo",
        ]
        assert order == ["launcher", "environment"]

    def test_build_failure_does_not_retry(self) -> None:
        """A reachable primary means pipx's error is not an outage."""
        installer, runner = _installer(install=[failed(returncode=1)], remote=[ok()])
        with patch.object(ShellEnvironmentDefaults, "finalize_launcher") as finalize:
            with pytest.raises(subprocess.CalledProcessError):
                Updater.invoke(ref="main", installer=installer)
        assert len(_installs(runner=runner)) == 1
        finalize.assert_not_called()

    def test_both_installs_fail_without_finalization(self) -> None:
        """Mirror errors propagate without touching shell state or looping."""
        installer, runner = _installer(install=[failed(returncode=1)], remote=[failed(returncode=128)])
        with (
            patch.object(ShellEnvironmentDefaults, "finalize_launcher") as finalize,
            patch.object(ShellEnvironmentDefaults, "ensure") as ensure,
        ):
            with pytest.raises(subprocess.CalledProcessError):
                Updater.invoke(ref="main", installer=installer)
        assert len(_installs(runner=runner)) == 2
        finalize.assert_not_called()
        ensure.assert_not_called()

    @pytest.mark.parametrize("fallback", ["", Updater.REPO_URL])
    def test_disabled_or_duplicate_fallback_does_not_probe(
        self, fallback: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Disabled fallback propagates the original install failure immediately."""
        monkeypatch.setenv(name="SLO_REPO_FALLBACK_URL", value=fallback)
        installer, runner = _installer(install=[failed(returncode=1)])
        with pytest.raises(subprocess.CalledProcessError):
            Updater.invoke(ref="main", installer=installer)
        assert len(_installs(runner=runner)) == 1
        assert _remote_urls(runner=runner) == []

    def test_custom_primary_does_not_fall_back_to_slo(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A fork install must never silently switch repositories."""
        monkeypatch.setenv(name="SLO_REPO_URL", value="https://example.org/fork.git")
        assert Updater._fallback_repo_url() == ""
        assert Updater._pipx_spec(ref="main").startswith("git+https://example.org/fork.git@")
        monkeypatch.setenv(name="SLO_REPO_FALLBACK_URL", value="https://example.net/fork.git")
        assert Updater._fallback_repo_url() == "https://example.net/fork.git"

    def test_missing_pipx_does_not_retry(self) -> None:
        """Missing local executables are not repository failures."""
        installer, runner = _installer(install=[FileNotFoundError("pipx")])
        with pytest.raises(FileNotFoundError):
            Updater.invoke(ref="main", installer=installer)
        assert len(_installs(runner=runner)) == 1
        assert _remote_urls(runner=runner) == []


class TestMirrorReleaseLookup:
    """Release selection falls back only on transport failure, not absent tags."""

    @pytest.mark.parametrize(
        "failure",
        [failed(returncode=128), subprocess.TimeoutExpired(cmd=["git"], timeout=30)],
    )
    def test_outage_resolves_numeric_latest_on_mirror(self, failure: ScriptedAnswer) -> None:
        """Mirror tags use the same numeric ordering and URL as normal lookup."""
        tags: str = "a\trefs/tags/v1.9.0\nb\trefs/tags/v1.10.0\n"
        installer, runner = _installer(remote=[failure, ok(stdout=tags)])
        assert Updater.resolve_latest_release_tag(installer=installer) == "v1.10.0"
        assert _remote_urls(runner=runner) == [Updater.REPO_URL, Updater.FALLBACK_REPO_URL]

    def test_no_tags_on_reachable_primary_does_not_switch_sources(self) -> None:
        """No releases is a semantic error rather than an outage."""
        installer, runner = _installer(remote=[ok(stdout="")])
        with pytest.raises(SystemExit, match="no vX.Y.Z"):
            Updater.resolve_latest_release_tag(installer=installer)
        assert len(_remote_urls(runner=runner)) == 1

    def test_both_remotes_fail(self) -> None:
        """A mirror outage surfaces its transport error after one retry."""
        installer, runner = _installer(remote=[failed(returncode=128)])
        with pytest.raises(subprocess.CalledProcessError):
            Updater.resolve_latest_release_tag(installer=installer)
        assert len(_remote_urls(runner=runner)) == 2

    def test_disabled_fallback_stops_tag_lookup(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An explicit opt-out applies to discovery as well as installation."""
        monkeypatch.setenv(name="SLO_REPO_FALLBACK_URL", value="")
        installer, runner = _installer(remote=[failed(returncode=128)])
        with pytest.raises(subprocess.CalledProcessError):
            Updater.resolve_latest_release_tag(installer=installer)
        assert len(_remote_urls(runner=runner)) == 1

    @pytest.mark.parametrize(
        "failure",
        [failed(returncode=128), subprocess.TimeoutExpired(cmd=["git"], timeout=30)],
    )
    def test_probe_failure_is_unavailable(self, failure: ScriptedAnswer) -> None:
        """Both nonzero git and timeout report an unavailable primary."""
        installer, _ = _installer(remote=[failure])
        assert Updater._remote_available(repo_url=Updater.REPO_URL, installer=installer) is False

    def test_probe_has_timeout_and_does_not_embed_tokens(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Git authentication is external; sensitive setup tokens never enter argv."""
        monkeypatch.setenv(name="GITHUB_SLOSTACK_TOKEN", value="test-secret")
        installer, runner = _installer(remote=[ok()])
        installer.ls_remote(repo_url=Updater.FALLBACK_REPO_URL)
        assert "test-secret" not in str(runner.calls[0].args)
        assert runner.calls[0].timeout_seconds == 30
        assert runner.calls[0].env["GIT_TERMINAL_PROMPT"] == "0"
