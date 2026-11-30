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
    current = notes.split(f"## [{version}] — ", 1)[1].split("\n## [", 1)[0]
    assert "OpenRouter" in current
    assert "64,000" in current
    assert "8,192" in current


def test_v0350_release_metadata_and_notes_cover_connector_workflows() -> None:
    """Align v0.35.0 package metadata and release notes without changing launcher contracts."""
    project: dict[str, object] = tomllib.loads((APP_ROOT / "pyproject.toml").read_text())["project"]
    release_notes: str = (APP_ROOT / "CHANGELOG.md").read_text()

    assert project["version"] == "0.35.0"
    assert project["scripts"] == {"slo": "src.cli:main", "slo-entry": "src.cli:main"}
    assert "## [0.35.0] — " in release_notes
    for capability in ("Gmail", "Google Drive", "Telegram Bot", "MCP"):
        assert capability in release_notes


def test_v0350_release_notes_follow_the_published_v0340_release() -> None:
    """Keep the published v0.34.0 notes and describe v0.35.0 changes relative to that tag."""
    release_notes: str = (APP_ROOT / "CHANGELOG.md").read_text()
    current_notes: str = release_notes.split("## [0.35.0] — ", 1)[1].split("\n## [", 1)[0]
    headings: list[str] = [line for line in release_notes.splitlines() if line.startswith("## [")]

    assert headings[:3] == [
        "## [0.35.0] — 2026-11-30",
        "## [0.34.0] — 2026-11-26",
        "## [0.33.0] — 2026-11-24",
    ]
    assert "since v0.34.0" in current_notes
    assert "since v0.33.0" not in current_notes


def test_runner_defaults_cover_inherited_jobs_and_preserve_macos() -> None:
    """Require both runner tags, including jobs supplied by GitLab's include."""
    pipeline = yaml.safe_load((APP_ROOT.parent / ".gitlab-ci.yml").read_text())
    required = {"mgr-01", "shared"}
    assert set(pipeline["default"]["tags"]) == required
    assert set(pipeline["macos-installer-smoke"]["tags"]) == required | {"macos"}
    assert pipeline["include"] == [{"template": "Security/Secret-Detection.gitlab-ci.yml"}]
    for name, job in pipeline.items():
        if not isinstance(job, dict) or name in {"default", "variables"}:
            continue
        if "trigger" in job:
            assert "tags" not in job, name
            continue
        if "tags" in job:
            assert required <= set(job["tags"]), name
        assert job.get("inherit", {}).get("default", True) is not False, name
