"""Tests for VisualizerLauncher — auto-launch of ``slo visualize`` in a new window."""

from __future__ import annotations

import os
import shlex
from pathlib import Path
from typing import Optional
from unittest.mock import patch

import pytest

from config import cfg as cfg_module
from src.agents.slo_agent.herdr.dao import VisualizerLaunchOutcomeDAO
from src.tui.visualizer_launcher import VisualizerLauncher
from tests.tui.test_chat_transcript_app_integration import ObservedSession, session_config
from tests.tui.test_workflow_visualizer_request import terminal_app_stub

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _clear_slo_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove all forwarded SLO_* env vars so export output is deterministic.

    Args:
        monkeypatch (pytest.MonkeyPatch): Fixture used to delete env vars.
    """
    for key in (
        "SLO_HOME",
        "SLO_ENV",
        "SLO_APP_NAME",
        "SLO_VISUALIZER_REFRESH_SECONDS",
        "SLO_VISUALIZER_TERMINAL_APP",
        "SLO_AUTO_VISUALIZE",
        "PYTHONPATH",
    ):
        monkeypatch.delenv(key, raising=False)


# ---------------------------------------------------------------------------
# _visualize_argv
# ---------------------------------------------------------------------------


class TestVisualizeArgv:
    """The bare ``slo visualize`` argv is well-formed."""

    def test_includes_session_and_follow(self) -> None:
        """The argv carries --session <id> and --follow."""
        argv = VisualizerLauncher._visualize_argv(parent_session_id="sess-42")

        assert "visualize" in argv
        assert argv[-3:] == ["--session", "sess-42", "--follow"]

    def test_prefers_slo_binary_when_on_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When ``slo`` is on PATH the entrypoint is that single executable."""
        monkeypatch.setattr(
            "src.tui.visualizer_launcher.shutil.which",
            lambda name: "/usr/local/bin/slo",
        )
        argv = VisualizerLauncher._visualize_argv(parent_session_id="s")

        assert argv[0] == "/usr/local/bin/slo"
        assert argv[1] == "visualize"

    def test_falls_back_to_python_module_when_no_binary(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Without ``slo`` on PATH it falls back to ``<python> -m src.cli``."""
        monkeypatch.setattr(
            "src.tui.visualizer_launcher.shutil.which",
            lambda name: None,
        )
        argv = VisualizerLauncher._visualize_argv(parent_session_id="s")

        assert argv[1:3] == ["-m", "src.cli"]
        assert argv[3] == "visualize"

    @pytest.mark.parametrize(
        argnames=("theme_name", "theme_option"),
        argvalues=[(None, []), ("slo-default", ["--theme", "slo-default"])],
        ids=["default-theme", "named-theme"],
    )
    def test_only_a_named_theme_adds_the_theme_option(
        self, monkeypatch: pytest.MonkeyPatch, theme_name: Optional[str], theme_option: list[str]
    ) -> None:
        """Without a theme the argv is exactly today's; with one, only its two values are added."""
        monkeypatch.setattr("src.tui.visualizer_launcher.shutil.which", lambda name: "/usr/local/bin/slo")

        argv: list[str] = VisualizerLauncher._visualize_argv(
            parent_session_id="sess-42", theme_name=theme_name
        )

        assert argv == [
            "/usr/local/bin/slo",
            "visualize",
            "--session",
            "sess-42",
            "--follow",
            *theme_option,
        ]


# ---------------------------------------------------------------------------
# _shell_command / _env_export_prefix
# ---------------------------------------------------------------------------


class TestShellCommand:
    """The shell one-liner forwards allowlisted env, cds, and runs visualize."""

    def test_forwards_only_allowlisted_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """SLO_HOME is forwarded; secrets and Python import paths are not."""
        _clear_slo_env(monkeypatch)
        monkeypatch.setenv("SLO_HOME", "/tmp/slo-home")
        monkeypatch.setenv("SLO_ANTHROPIC_API_KEY", "sk-secret")
        monkeypatch.setenv("PYTHONPATH", "/hostile/project")

        command = VisualizerLauncher._shell_command(parent_session_id="s")

        assert "export SLO_HOME=/tmp/slo-home" in command
        assert "sk-secret" not in command
        assert "SLO_ANTHROPIC_API_KEY" not in command
        assert "PYTHONPATH" not in command
        assert "/hostile/project" not in command

    def test_quotes_paths_with_spaces(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A SLO_HOME containing a space is shell-quoted."""
        _clear_slo_env(monkeypatch)
        monkeypatch.setenv("SLO_HOME", "/tmp/my slo home")

        command = VisualizerLauncher._shell_command(parent_session_id="s")

        assert f"export SLO_HOME={shlex.quote('/tmp/my slo home')}" in command

    def test_includes_cd_and_visualize(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The command cds to the current working dir then runs visualize."""
        _clear_slo_env(monkeypatch)

        command = VisualizerLauncher._shell_command(parent_session_id="s")

        assert f"cd {shlex.quote(os.getcwd())}" in command
        assert "visualize --session s --follow" in command


# ---------------------------------------------------------------------------
# platform argv builders
# ---------------------------------------------------------------------------


class TestMacosArgv:
    """macOS uses osascript to drive a terminal application."""

    def test_default_targets_terminal_app(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """With no override the AppleScript targets Terminal.app via do script."""
        monkeypatch.setattr("src.tui.visualizer_launcher.cfg_module.VISUALIZER_TERMINAL_APP", None)
        argv = VisualizerLauncher._macos_argv(command="echo hi")

        assert argv[0] == "osascript"
        assert argv[1] == "-e"
        assert 'tell application "Terminal"' in argv[2]
        assert "do script" in argv[2]

    def test_iterm_override_uses_iterm_script(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An iTerm override produces an iTerm-flavoured AppleScript."""
        monkeypatch.setattr("src.tui.visualizer_launcher.cfg_module.VISUALIZER_TERMINAL_APP", "iTerm")
        argv = VisualizerLauncher._macos_argv(command="echo hi")

        assert 'tell application "iTerm"' in argv[2]
        assert "write text" in argv[2]

    def test_command_with_quotes_is_escaped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Double quotes in the command are escaped for the AppleScript string."""
        monkeypatch.setattr("src.tui.visualizer_launcher.cfg_module.VISUALIZER_TERMINAL_APP", None)
        argv = VisualizerLauncher._macos_argv(command='echo "x"')

        assert '\\"x\\"' in argv[2]


class TestLinuxArgv:
    """Linux resolves a terminal emulator and wraps the command."""

    def test_returns_none_when_no_emulator(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No emulator on PATH → None (unsupported)."""
        monkeypatch.setattr("src.tui.visualizer_launcher.cfg_module.VISUALIZER_TERMINAL_APP", None)
        monkeypatch.setattr("src.tui.visualizer_launcher.shutil.which", lambda name: None)

        assert VisualizerLauncher._linux_argv(command="echo hi") is None

    def test_uses_resolved_emulator(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A resolved emulator is used with a bash -lc wrapper."""
        monkeypatch.setattr("src.tui.visualizer_launcher.cfg_module.VISUALIZER_TERMINAL_APP", None)
        monkeypatch.setattr(
            "src.tui.visualizer_launcher.shutil.which",
            lambda name: "/usr/bin/xterm" if name == "xterm" else None,
        )
        argv = VisualizerLauncher._linux_argv(command="echo hi")

        assert argv is not None
        assert argv[0] == "/usr/bin/xterm"
        assert "bash" in argv
        assert "echo hi; exec bash" in argv[-1]


# ---------------------------------------------------------------------------
# _build_argv platform dispatch
# ---------------------------------------------------------------------------


class TestBuildArgv:
    """Platform dispatch selects the right builder or returns None."""

    def test_windows_is_unsupported(self) -> None:
        """win32 returns None."""
        result = VisualizerLauncher._build_argv(parent_session_id="s", platform="win32")
        assert result is None

    def test_darwin_returns_osascript(self) -> None:
        """darwin returns an osascript argv."""
        result = VisualizerLauncher._build_argv(parent_session_id="s", platform="darwin")
        assert result is not None
        assert result[0] == "osascript"


# ---------------------------------------------------------------------------
# launch()
# ---------------------------------------------------------------------------


class TestLaunch:
    """End-to-end launch behaviour with an injected spawner."""

    def test_disabled_returns_false_without_spawning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """SLO_AUTO_VISUALIZE=0 skips the launch entirely."""
        monkeypatch.setenv("SLO_AUTO_VISUALIZE", "0")
        spawned: list[list[str]] = []

        result = VisualizerLauncher.launch(
            parent_session_id="s",
            spawn=lambda argv: spawned.append(argv),
            platform="darwin",
        )

        assert result is False
        assert spawned == []

    def test_empty_session_id_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An empty parent session id is a no-op."""
        monkeypatch.setenv("SLO_AUTO_VISUALIZE", "1")
        spawned: list[list[str]] = []

        result = VisualizerLauncher.launch(
            parent_session_id="",
            spawn=lambda argv: spawned.append(argv),
            platform="darwin",
        )

        assert result is False
        assert spawned == []

    def test_unsupported_platform_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An unsupported platform returns False and does not spawn."""
        monkeypatch.setenv("SLO_AUTO_VISUALIZE", "1")
        spawned: list[list[str]] = []

        result = VisualizerLauncher.launch(
            parent_session_id="s",
            spawn=lambda argv: spawned.append(argv),
            platform="win32",
        )

        assert result is False
        assert spawned == []

    def test_success_spawns_and_returns_true(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A supported platform spawns the terminal argv and returns True."""
        monkeypatch.setenv("SLO_AUTO_VISUALIZE", "1")
        spawned: list[list[str]] = []

        result = VisualizerLauncher.launch(
            parent_session_id="sess-99",
            spawn=lambda argv: spawned.append(argv),
            platform="darwin",
        )

        assert result is True
        assert len(spawned) == 1
        assert spawned[0][0] == "osascript"
        assert "sess-99" in spawned[0][2]

    def test_spawn_failure_is_swallowed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A raising spawner is caught and reported as False."""
        monkeypatch.setenv("SLO_AUTO_VISUALIZE", "1")

        def _boom(_argv: list[str]) -> None:
            raise OSError("no window server")

        result = VisualizerLauncher.launch(
            parent_session_id="s",
            spawn=_boom,
            platform="darwin",
        )

        assert result is False


# ---------------------------------------------------------------------------
# Suite-wide real-terminal guard (tests/conftest.py)
# ---------------------------------------------------------------------------


class TestSuiteNeverSpawnsRealTerminals:
    """The autouse guard keeps tests from opening terminal windows.

    ``launch()`` with no injected spawner falls through to
    ``VisualizerLauncher._default_spawn``, which on a developer machine opens
    a REAL Terminal/iTerm window running ``slo visualize --follow`` that
    outlives the test suite. ``tests/conftest.py`` stubs that seam for every
    test; these regression tests fail loudly if the guard is ever removed.
    """

    def test_default_spawn_is_stubbed_suite_wide(self) -> None:
        """The autouse fixture replaced ``_default_spawn`` with the test stub."""
        assert getattr(VisualizerLauncher._default_spawn, "__test_stub__", False) is True

    def test_unpatched_launch_spawns_no_real_process(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The worst case — auto-visualize on, no injected spawner — stays inert.

        This is the exact path an unpatched TUI test takes when it streams a
        ``sub_agent_spawned`` event or a ``launch_workflow`` tool result:
        ``launch()`` must still report success semantics without any
        ``subprocess.Popen`` ever running.
        """
        import subprocess

        monkeypatch.setenv("SLO_AUTO_VISUALIZE", "1")

        def _forbidden(*args: object, **kwargs: object) -> None:
            raise AssertionError("a test tried to open a real terminal window via subprocess.Popen")

        monkeypatch.setattr(subprocess, "Popen", _forbidden)

        result = VisualizerLauncher.launch(parent_session_id="sess-guard", platform="darwin")

        assert result is True  # stubbed spawn "succeeds" — but no process exists


@pytest.mark.parametrize("failure", ["discovery", "spawn"])
async def test_real_platform_launch_error_outcome(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """Real synchronous launch errors become typed failure without an OS spawn."""
    monkeypatch.setenv("SLO_AUTO_VISUALIZE", "1")
    guarded_spawn = VisualizerLauncher._default_spawn
    assert getattr(guarded_spawn, "__test_stub__", False)

    def discover(*, parent_session_id: str, platform: str, theme_name: Optional[str]) -> list[str]:
        """Fail discovery or supply harmless argv for the injected spawn boundary."""
        if failure == "discovery":
            raise RuntimeError("test discovery error")
        return ["test-terminal", parent_session_id]

    def spawn(argv: list[str]) -> object:
        """Represent a failed spawn submission without executing any process."""
        raise RuntimeError("test spawn error")

    with (
        patch.object(VisualizerLauncher, "_build_argv", side_effect=discover),
        patch.object(VisualizerLauncher, "_default_spawn", side_effect=spawn) as submitted,
    ):
        outcome = await VisualizerLauncher._launch_platform_joined(parent_session_id="captured-parent")
    assert outcome.status == "failed"
    assert submitted.call_count == (failure == "spawn")


class TestLaunchEligibility:
    """One rule admits a launch: an operator request or the auto-visualize setting."""

    @pytest.mark.parametrize(
        argnames=("requested_by_operator", "auto_visualize", "expected"),
        argvalues=[(False, "0", False), (False, "1", True), (True, "0", True), (True, "1", True)],
        ids=["automatic-setting-off", "automatic-setting-on", "operator-setting-off", "operator-setting-on"],
    )
    def test_is_launch_allowed(
        self,
        monkeypatch: pytest.MonkeyPatch,
        requested_by_operator: bool,
        auto_visualize: str,
        expected: bool,
    ) -> None:
        """Only an automatic request with the setting off is refused."""
        monkeypatch.setenv(name="SLO_AUTO_VISUALIZE", value=auto_visualize)

        allowed: bool = VisualizerLauncher.is_launch_allowed(requested_by_operator=requested_by_operator)

        assert allowed is expected


class TestOperatorRequestedLaunch:
    """An explicit operator request bypasses only the auto-visualize setting."""

    def test_operator_request_spawns_with_auto_visualize_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """SLO_AUTO_VISUALIZE=0 still spawns when the operator asked for the viewer."""
        monkeypatch.setenv(name="SLO_AUTO_VISUALIZE", value="0")
        spawned: list[list[str]] = []

        launched: bool = VisualizerLauncher.launch(
            parent_session_id="sess-asked",
            spawn=lambda argv: spawned.append(argv),
            platform="darwin",
            requested_by_operator=True,
        )

        assert launched is True
        assert "sess-asked" in spawned[0][2]

    def test_operator_request_keeps_the_empty_session_guard(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Bypassing the setting does not bypass the empty parent guard."""
        monkeypatch.setenv(name="SLO_AUTO_VISUALIZE", value="0")
        spawned: list[list[str]] = []

        launched: bool = VisualizerLauncher.launch(
            parent_session_id="",
            spawn=lambda argv: spawned.append(argv),
            platform="darwin",
            requested_by_operator=True,
        )

        assert launched is False
        assert spawned == []

    async def test_async_operator_request_reaches_the_platform_spawn(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The public async route opens the platform window with auto-visualize off."""
        monkeypatch.setenv(name="SLO_AUTO_VISUALIZE", value="0")
        monkeypatch.setattr(
            target=cfg_module,
            name="VISUALIZER_TERMINAL_APP",
            value=str(terminal_app_stub(tmp_path=tmp_path)),
        )
        session: ObservedSession = ObservedSession(config=session_config(tmp_path=tmp_path), trace=[])
        assert session.workflow_visualizer_destination == "platform"

        outcome: VisualizerLaunchOutcomeDAO = await VisualizerLauncher.launch_async(
            parent_session_id="sess-asked",
            session=session,
            requested_by_operator=True,
        )

        assert outcome.status == "opened"
