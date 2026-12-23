"""Offline guards for the bounded Feature 89 release candidate configuration."""

from pathlib import Path
import tomllib

import yaml  # type: ignore[import-untyped]

APP_ROOT = Path(__file__).resolve().parents[1]


def test_release_candidate_version_and_notes_agree() -> None:
    """Keep current metadata and release notes aligned without installing it."""
    project = tomllib.loads((APP_ROOT / "pyproject.toml").read_text())
    version = project["project"]["version"]
    notes = (APP_ROOT / "CHANGELOG.md").read_text()
    assert f"## [{version}] — " in notes
    for identity in ("gpt-6-luna", "gpt-6-sol", "gpt-6.1-sol", "openrouter:typesafe/jev-router"):
        assert identity in notes
    assert "subscription OAuth" in notes
    assert "not live entitlement" in notes
    v0350_notes = notes.split("## [0.35.0] — ", 1)[1].split("\n## [", 1)[0]
    assert "OpenRouter" in v0350_notes
    assert "64,000" in v0350_notes
    assert "8,192" in v0350_notes


def test_v0361_release_metadata_and_notes_cover_desktop_and_bridge_changes() -> None:
    """Align v0.36.1 package metadata and release notes without changing launcher contracts."""
    project: dict[str, object] = tomllib.loads((APP_ROOT / "pyproject.toml").read_text())["project"]
    release_notes: str = (APP_ROOT / "CHANGELOG.md").read_text()
    current_notes: str = release_notes.split("## [0.36.1] — ", 1)[1].split("\n## [", 1)[0]

    assert project["scripts"] == {"slo": "src.cli:main", "slo-entry": "src.cli:main"}
    for change in ("Slo Desktop", "build-dmg.sh", "1,000,000", "tool_input_malformed", "Ctrl+Shift+F"):
        assert change in current_notes
    for change in ("gpt-6.1-terra", "Kimi K3", "JSON", "slostack/slo-desktop"):
        assert change in current_notes
    for budget in ("120-second", "Docker", "pipx", "165 minutes", "CI_JOB_TIMEOUT"):
        assert budget in current_notes
    for capability in ("Gmail", "Google Drive", "Telegram Bot", "MCP"):
        assert capability in release_notes


def test_v0361_release_notes_follow_the_v0351_tag() -> None:
    """Keep the tagged v0.35.1 notes and describe v0.36.1 changes relative to that tag."""
    release_notes: str = (APP_ROOT / "CHANGELOG.md").read_text()
    current_notes: str = release_notes.split("## [0.36.1] — ", 1)[1].split("\n## [", 1)[0]
    v0351_notes: str = release_notes.split("## [0.35.1] — ", 1)[1].split("\n## [", 1)[0]
    headings: list[str] = [line for line in release_notes.splitlines() if line.startswith("## [")]

    assert sum(line.startswith("## [0.36.1]") for line in headings) == 1
    start: int = headings.index("## [0.36.1] — 2026-12-08")
    assert headings[start : start + 6] == [
        "## [0.36.1] — 2026-12-08",
        "## [0.36.0] — 2026-12-08",
        "## [0.35.1] — 2026-12-01",
        "## [0.35.0] — 2026-11-30",
        "## [0.34.0] — 2026-11-26",
        "## [0.33.0] — 2026-11-24",
    ]
    assert "since v0.35.1" in current_notes
    assert "since v0.35.0" in v0351_notes


def test_every_job_runs_on_shared_runners_and_only_two_add_a_capability() -> None:
    """Every job, GitLab's included ones too, runs on `shared`; two jobs also name a capability they need."""
    capability_tags: dict[str, list[str]] = {
        "macos-installer-smoke": ["shared", "macos"],
        # Docker-in-Docker needs the runner that allows privileged containers.
        "release-docker-installer-matrix": ["shared", "mgr-01"],
    }
    pipeline = yaml.safe_load((APP_ROOT.parent / ".gitlab-ci.yml").read_text())
    assert pipeline["default"]["tags"] == ["shared"]
    assert pipeline["include"] == [{"template": "Security/Secret-Detection.gitlab-ci.yml"}]
    for name, job in pipeline.items():
        if not isinstance(job, dict) or name in {"default", "variables"}:
            continue
        assert job.get("tags") == capability_tags.get(name), name
        assert job.get("inherit", {}).get("default", True) is not False, name
