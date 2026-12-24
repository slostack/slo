"""B18: the test-verification-policy examples pass the test hygiene checks TST001 and TST002."""

from __future__ import annotations

import ast
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.agents.skills.skill_examples import RunnableExampleDAO, runnable_examples

# These tests only extract the policy's marked blocks and run the verifier over them as text.
# They never execute the blocks: the fragments use fixtures that exist only in Sentinel.
POLICY_PATH: Path = Path(__file__).resolve().parents[3] / "skills/coding/test-verification-policy/SKILL.md"
VERIFIER: str = "slo-python-verifier"
TEST_HYGIENE_CODES: tuple[str, ...] = ("TST001", "TST002")
TEST_HYGIENE_CONFIG: str = f"[python]\nenabled = {json.dumps(list(TEST_HYGIENE_CODES))}\n"
POLICY_SLUGS: tuple[str, ...] = (
    "policy-slo-tui-journey",
    "policy-slo-injected-stub",
    "policy-sentinel-app-service",
    "policy-sentinel-controller",
    "policy-domain-service-rule",
    "policy-domain-service-scenarios",
)
SENTINEL_SLUGS: tuple[str, ...] = ("policy-sentinel-app-service", "policy-sentinel-controller")


def _examples() -> dict[str, RunnableExampleDAO]:
    """Read the policy's marked examples through the shared slo helper."""
    return runnable_examples(text=POLICY_PATH.read_text(encoding="utf-8"))


def _skip_unless_verifier_ships(*, codes: tuple[str, ...], probe_root: Path) -> None:
    """Skip when the installed verifier is missing or lacks ``codes``; fail on any other probe result.

    The probe verifies an empty folder in a project whose .slo/verify.toml enables exactly ``codes``.
    a.1 rejects an unknown enabled code with exit 2 and "unknown check code" before reading any file.
    Identical copy in test_auth_security_examples.py (a.6); keep both the same.
    """
    needed: str = ", ".join(codes)
    if shutil.which(VERIFIER) is None:
        missing: str = f"{VERIFIER} not on PATH; B18 needs {needed} (slo install {VERIFIER})"
        pytest.skip(missing)  # slo: ignore[TST002] environment probe, not a deferred test
    (probe_root / ".slo").mkdir(parents=True)
    (probe_root / ".slo" / "verify.toml").write_text(
        f"[python]\nenabled = {json.dumps(list(codes))}\n", encoding="utf-8"
    )
    (probe_root / "empty").mkdir()
    probe: subprocess.CompletedProcess[str] = subprocess.run(
        [VERIFIER, "verify", "empty", "--format", "json", "--python", sys.executable],
        cwd=probe_root,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if probe.returncode == 2 and "unknown check code" in probe.stderr:
        outdated: str = f"installed {VERIFIER} lacks {needed}; run: slo verifier update {VERIFIER}"
        pytest.skip(outdated)  # slo: ignore[TST002] environment probe, not a deferred test
    assert (probe.returncode, probe.stdout.strip()) == (
        0,
        "[]",
    ), f"verifier probe: exit {probe.returncode}: {probe.stderr}"


def test_policy_examples_are_marked_and_flush_instead_of_commit() -> None:
    """WHEN      the policy's marked python examples are read
    THEN      all six exist and parse
    AND THEN  none awaits 'async_db_session.commit()' and both Sentinel examples flush
    """
    examples: dict[str, RunnableExampleDAO] = _examples()
    assert set(POLICY_SLUGS) <= set(examples)
    for slug in POLICY_SLUGS:
        assert examples[slug].language == "python"
        ast.parse(examples[slug].source)
    assert [slug for slug in POLICY_SLUGS if "await async_db_session.commit()" in examples[slug].source] == []
    for slug in SENTINEL_SLUGS:
        assert "await async_db_session.flush()" in examples[slug].source


def test_policy_examples_pass_test_hygiene_checks(tmp_path: Path) -> None:
    """WHEN      every marked example of the policy is verified as a test file
    THEN      slo-python-verifier exits 0 with no TST001 or TST002 finding
    """
    _skip_unless_verifier_ships(codes=TEST_HYGIENE_CODES, probe_root=tmp_path / "probe")
    examples: dict[str, RunnableExampleDAO] = _examples()
    examples_dir: Path = tmp_path / "tests" / "skill_examples"
    examples_dir.mkdir(parents=True)
    for slug in POLICY_SLUGS:
        (examples_dir / f"test_{slug.replace('-', '_')}.py").write_text(
            examples[slug].source + "\n", encoding="utf-8"
        )
    (tmp_path / ".slo").mkdir()
    (tmp_path / ".slo" / "verify.toml").write_text(TEST_HYGIENE_CONFIG, encoding="utf-8")
    completed: subprocess.CompletedProcess[str] = subprocess.run(
        [VERIFIER, "verify", "tests", "--format", "json", "--python", sys.executable],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    lines: list[str] = [
        f"{f['path']}:{f['line']}:{f['column']}: {f['code']} {f['message']}"
        for f in json.loads(completed.stdout or "[]")
    ]
    assert (completed.returncode, lines) == (0, []), completed.stderr
