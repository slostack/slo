"""B18: the auth-security-patterns examples agree with SEC001 and SEC002.

These tests only extract the skill's marked blocks and run the verifier over them as text.
They never execute the blocks: they are fragments (no main(), undefined names).
"""

import ast
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.agents.skills.skill_examples import RunnableExampleDAO, runnable_examples

SKILL: Path = Path(__file__).resolve().parents[3] / "skills/languages/python/auth-security-patterns/SKILL.md"
VERIFIER: str = "slo-python-verifier"
SEC_CODES: tuple[str, ...] = ("SEC001", "SEC002")
SEC_CONFIG: str = f"[python]\nenabled = {json.dumps(list(SEC_CODES))}\n"
ALLOWED: str = "aud, exp, iat, iss, nbf, session_id, token_type"
BAD: str = "src/skill_examples/auth_jwt_payload_bad.py"
EXPECTED: list[str] = [
    f"{BAD}:6:12: SEC002 jwt.encode payload key 'user_id' is not allowed; allowed: {ALLOWED}",
    f"{BAD}:6:12: SEC002 jwt.encode payload key 'email' is not allowed; allowed: {ALLOWED}",
    f"{BAD}:15:12: SEC002 jwt.encode payload must be a dict literal; got 'payload'",
]
SLUGS: tuple[str, ...] = ("auth-password-hashing", "auth-jwt-payload-bad", "auth-jwt-payload-good")


def _examples() -> dict[str, RunnableExampleDAO]:
    """Read the skill's marked examples through the shared slo helper."""
    return runnable_examples(text=SKILL.read_text(encoding="utf-8"))


def _skip_unless_verifier_ships(*, codes: tuple[str, ...], probe_root: Path) -> None:
    """Skip when the installed verifier is missing or lacks ``codes``; fail on any other probe result.

    The probe verifies an empty folder in a project whose .slo/verify.toml enables exactly ``codes``.
    a.1 rejects an unknown enabled code with exit 2 and "unknown check code" before reading any file.
    Identical copy in test_test_verification_policy_examples.py (a.5); keep both the same.
    """
    needed: str = ", ".join(codes)
    if shutil.which(VERIFIER) is None:
        missing: str = f"{VERIFIER} not on PATH; B18 needs {needed} (slo install {VERIFIER})"
        pytest.skip(missing)  # slo: ignore[TST002] environment probe, not a deferred test
    (probe_root / ".slo").mkdir(parents=True)
    (probe_root / ".slo" / "verify.toml").write_text(f"[python]\nenabled = {json.dumps(list(codes))}\n", encoding="utf-8")
    (probe_root / "empty").mkdir()
    probe: subprocess.CompletedProcess[str] = subprocess.run(
        [VERIFIER, "verify", "empty", "--format", "json", "--python", sys.executable],
        cwd=probe_root, capture_output=True, text=True, check=False, timeout=60,
    )
    if probe.returncode == 2 and "unknown check code" in probe.stderr:
        outdated: str = f"installed {VERIFIER} lacks {needed}; run: slo verifier update {VERIFIER}"
        pytest.skip(outdated)  # slo: ignore[TST002] environment probe, not a deferred test
    assert (probe.returncode, probe.stdout.strip()) == (0, "[]"), f"verifier probe: exit {probe.returncode}: {probe.stderr}"


def test_security_examples_are_marked_and_parse() -> None:
    """WHEN the skill is read THEN the three marked Python examples exist and parse."""
    examples: dict[str, RunnableExampleDAO] = _examples()
    assert set(SLUGS) <= set(examples)
    for slug in SLUGS:
        assert examples[slug].language == "python"
        ast.parse(examples[slug].source)


def test_security_examples_pass_sec_checks(tmp_path: Path) -> None:
    """WHEN the verifier checks the extracted examples with SEC001 and SEC002 enabled
    THEN the Good examples yield nothing
    AND THEN the Bad example yields exactly the three documented SEC002 lines.
    """
    _skip_unless_verifier_ships(codes=SEC_CODES, probe_root=tmp_path / "probe")
    examples: dict[str, RunnableExampleDAO] = _examples()
    target: Path = tmp_path / "src" / "skill_examples"
    target.mkdir(parents=True)
    for slug in SLUGS:
        (target / f"{slug.replace('-', '_')}.py").write_text(examples[slug].source + "\n", encoding="utf-8")
    (tmp_path / ".slo").mkdir()
    (tmp_path / ".slo" / "verify.toml").write_text(SEC_CONFIG, encoding="utf-8")
    completed: subprocess.CompletedProcess[str] = subprocess.run(
        [VERIFIER, "verify", "src", "--format", "json", "--python", sys.executable],
        cwd=tmp_path, capture_output=True, text=True, check=False, timeout=60,
    )
    lines: list[str] = [
        f"{f['path']}:{f['line']}:{f['column']}: {f['code']} {f['message']}" for f in json.loads(completed.stdout or "[]")
    ]
    assert (completed.returncode, lines) == (1, EXPECTED), completed.stderr
