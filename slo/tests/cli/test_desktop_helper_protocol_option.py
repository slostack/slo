"""Capability probe ``slo --desktop-helper-protocol`` (113.a.2.11 §3).

The desktop app runs this probe on a node before it starts a helper. The probe is a
top-level eager option: it prints the helper protocol version, exits 0 and starts
nothing. An older Slo rejects the unknown option instead, so the app never starts a
helper there. The tests run the real ``python -m src.cli`` entry point.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

PROBE_TIMEOUT_SECONDS: float = 60.0
"""A probe that starts a TUI or helper would block on stdin; the timeout turns that into a failure."""

SLO_ROOT: Path = Path(__file__).resolve().parents[2]


def run_slo(*, arguments: list[str]) -> subprocess.CompletedProcess[bytes]:
    """Run ``python -m src.cli`` with the given arguments and stdin a closed pipe.

    A run that wrongly starts a helper then sees end of stdin and ends, rather than hanging.

    Args:
        arguments (list[str]): Command-line arguments after the module name.

    Returns:
        subprocess.CompletedProcess[bytes]: Exit code, stdout and stderr of the run.
    """
    return subprocess.run(
        args=[sys.executable, "-m", "src.cli", *arguments],
        cwd=str(SLO_ROOT),
        env={**os.environ, "PYTHONPATH": str(SLO_ROOT)},
        input=b"",
        capture_output=True,
        timeout=PROBE_TIMEOUT_SECONDS,
        check=False,
    )


class TestDesktopHelperProtocolOption:
    """The probe answers with the protocol version and nothing else."""

    def test_prints_protocol_version_one_and_exits_zero_when_probed(self) -> None:
        """Stdout is exactly ``1`` and a newline, the fixed helper protocol version; the exit code is 0."""
        probe: subprocess.CompletedProcess[bytes] = run_slo(arguments=["--desktop-helper-protocol"])

        assert probe.returncode == 0
        assert probe.stdout == b"1\n"

    def test_starts_nothing_when_a_subcommand_follows_the_probe(self, isolated_slo_home: Path) -> None:
        """A helper named after the probe is not started, so the per-test SLO home stays empty."""
        probe: subprocess.CompletedProcess[bytes] = run_slo(
            arguments=["--desktop-helper-protocol", "desktop-helper"],
        )

        assert probe.returncode == 0
        assert probe.stdout == b"1\n"
        assert list(isolated_slo_home.iterdir()) == []

    def test_starts_nothing_when_a_workdir_follows_the_probe(
        self, tmp_path: Path, isolated_slo_home: Path
    ) -> None:
        """A directory after the probe opens no TUI and creates no session: the probe answers and exits."""
        probe: subprocess.CompletedProcess[bytes] = run_slo(
            arguments=["--desktop-helper-protocol", str(tmp_path)],
        )

        assert probe.returncode == 0
        assert probe.stdout == b"1\n"
        assert list(isolated_slo_home.iterdir()) == []
