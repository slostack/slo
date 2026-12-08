"""Offline checks for the nested installer deadlines used by release jobs."""

from pathlib import Path
from typing import Callable

import pytest
import yaml  # type: ignore[import-untyped]

from tests.cli import test_hosted_installer_smoke as hosted
from tests.cli import test_install_smoke as docker


@pytest.mark.parametrize(
    "job, scenario, command_budget, cases",
    [
        (
            "release-docker-installer-matrix",
            docker.test_installer_bootstraps_and_finalises_shell_environment,
            3600,
            1,
        ),
        (
            "release-pipx-recovery",
            hosted.test_direct_pipx_regeneration_recovers_through_packaged_finalizer,
            2 * 1800 + 3 * 120,
            2,
        ),
        (
            "hosted-installer-smoke",
            hosted.test_hosted_installer_installs_and_runs_the_tagged_product,
            1800 + 2 * 120,
            1,
        ),
        (
            "macos-installer-smoke",
            hosted.test_hosted_installer_installs_and_runs_the_tagged_product,
            1800 + 2 * 120,
            1,
        ),
    ],
)
def test_release_job_outlasts_installer_cases(
    job: str, scenario: Callable, command_budget: int, cases: int
) -> None:
    """Allow command cleanup per case and CI setup outside all serial cases."""
    (marker,) = (mark for mark in getattr(scenario, "pytestmark", []) if mark.name == "timeout")
    (seconds,) = marker.args
    assert seconds > command_budget
    pipeline = yaml.safe_load((Path(__file__).resolve().parents[3] / ".gitlab-ci.yml").read_text())
    job_minutes, unit = pipeline[job]["timeout"].split()
    assert unit == "minutes"
    assert int(job_minutes) * 60 >= seconds * cases + 15 * 60


def test_ordinary_smoke_checks_keep_suite_watchdog(pytestconfig: pytest.Config) -> None:
    """Simple offline smoke checks must not inherit the real install exception."""
    assert float(pytestconfig.getini("timeout")) == 120
    for owner in (
        hosted,
        docker,
        hosted.test_hosted_smoke_environment_uses_disposable_roots_and_retains_path,
        docker.test_requested_e2e_fails_when_docker_is_unavailable,
    ):
        marks = getattr(owner, "pytestmark", [])
        assert not any(mark.name == "timeout" for mark in (marks if isinstance(marks, list) else [marks]))
