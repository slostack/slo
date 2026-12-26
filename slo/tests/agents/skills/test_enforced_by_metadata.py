"""Spec 121.a.7: enforced_by metadata on Python skill rules stays honest and visible."""

from __future__ import annotations

from pathlib import Path

from src.agents.skills.registry import Skill, SkillRegistry, SkillRule

ROOT: Path = Path(__file__).resolve().parents[3]
SKILLS: Path = ROOT / "skills"
SHIPPED_VERIFIER_CODES: frozenset[str] = frozenset(
    {
        "KW001",
        "SVC001",
        "TOOL001",
        "TOOL002",
        "TOOL003",
        "RTR001",
        "DOM001",
        "TST001",
        "TST002",
        "SEC001",
        "SEC002",
    }
)
EXPECTED_ENFORCEMENT: dict[tuple[str, str], tuple[str, ...]] = {
    ("named-arguments-and-type-hints", "keyword-only-signatures"): ("KW001", "pyright-strict"),
    ("named-arguments-and-type-hints", "third-party-calls-named"): (),
    ("named-arguments-and-type-hints", "named-boolean-arguments"): (
        "ruff:FBT001",
        "ruff:FBT002",
        "ruff:FBT003",
    ),
    ("named-arguments-and-type-hints", "boolean-variables-named"): (),
    ("named-arguments-and-type-hints", "explicit-annotations"): (
        "ruff:ANN001",
        "ruff:ANN002",
        "ruff:ANN003",
        "ruff:ANN201",
        "ruff:ANN202",
        "ruff:ANN204",
        "ruff:ANN205",
        "ruff:ANN206",
    ),
    ("named-arguments-and-type-hints", "explicit-optional"): ("ruff:RUF013",),
    ("named-arguments-and-type-hints", "specific-container-types"): ("pyright-strict",),
    ("named-arguments-and-type-hints", "truthful-return-types"): ("pyright-strict",),
    ("named-arguments-and-type-hints", "local-variable-hints"): (),
    ("code-review-rules", "keyword-only-signatures"): ("KW001", "pyright-strict"),
    ("code-review-rules", "third-party-calls-named"): (),
    ("code-review-rules", "explicit-annotations"): (
        "ruff:ANN001",
        "ruff:ANN002",
        "ruff:ANN003",
        "ruff:ANN201",
        "ruff:ANN202",
        "ruff:ANN204",
        "ruff:ANN205",
        "ruff:ANN206",
    ),
    ("code-review-rules", "any-has-written-reason"): (),
    ("code-review-rules", "explicit-none-returns"): ("pyright-strict",),
    ("code-review-rules", "public-docstrings"): ("ruff:D",),
    ("code-review-rules", "google-style-docstrings"): ("ruff:D", "ruff:D417", "pydoclint"),
    ("code-review-rules", "declarative-method-structure"): (),
    ("code-review-rules", "tracked-skips"): ("TST002",),
    ("code-review-rules", "tracked-todos"): (),
    ("code-review-rules", "single-invoke-entry-point"): ("SVC001",),
    ("code-review-rules", "single-invoke-for-every-app-service"): (),
    ("code-review-rules", "invoke-is-orchestration-only"): (),
    ("code-review-rules", "enqueue-deduplication-id"): (),
    ("build-application-services", "single-invoke-entry-point"): ("SVC001",),
    ("build-application-services", "single-invoke-for-every-app-service"): (),
    ("build-application-services", "invoke-is-orchestration-only"): (),
    ("build-agent-tools", "tool-invoke-is-async-classmethod"): ("TOOL001",),
    ("build-agent-tools", "tool-returns-daos"): ("TOOL002",),
    ("build-agent-tools", "tool-bridge-shape"): ("TOOL003",),
    ("build-agent-tools", "project-logger-not-print"): ("ruff:T201",),
    ("build-agent-tools", "use-project-logger"): (),
    ("build-agent-tools", "tool-error-path-returns-empty-list"): (),
    ("build-routers", "no-direct-response-wrappers"): ("RTR001",),
    ("build-routers", "no-inline-response-dicts"): (),
    ("build-domain-features", "no-generic-state-setters"): ("DOM001",),
    ("build-domain-features", "state-transitions-use-mark-as"): (),
    ("test-domain-services", "tests-never-commit"): ("TST001",),
    ("test-domain-services", "tests-never-commit-sync"): (),
    ("auth-security-patterns", "bcrypt-work-factor"): ("SEC001",),
    ("auth-security-patterns", "jwt-session-reference-only"): ("SEC002",),
    ("auth-security-patterns", "no-weak-hashes"): ("ruff:S324", "ruff:TID251"),
    ("auth-security-patterns", "bcrypt-only-password-hashing"): (),
    ("auth-security-patterns", "checkpw-never-equals"): (),
    ("method-docstrings", "google-style-docstrings"): ("ruff:D", "ruff:D417", "pydoclint"),
    ("method-docstrings", "what-who-when-docs"): (),
    ("build-dbos-workflow-orchestration-pattern", "enqueue-deduplication-id"): (),
    ("test-verification-policy", "no-patching"): ("ruff:TID251",),
    ("test-verification-policy", "injected-stubs-for-collaborators"): (),
    ("review-feature-code", "caching-is-a-stated-decision"): (),
    ("review-feature-code", "brin-fits-row-order"): (),
    ("review-feature-code", "clickhouse-sort-key-fits-queries"): (),
}
VERIFIER_LINE: str = (
    "**Verifier:** rules in this skill's `enforced_by` metadata with a verifier code (such as `KW001`) "
    "are checked by `slo-python-verifier verify <changed .py files>`. If the command is missing, "
    "the check is skipped and the reviewer checks these rules by hand."
)


def _skills_with_rules() -> list[Skill]:
    """Load the committed tree once per test and keep skills that declare rules."""
    return [skill for skill in SkillRegistry.load(skills_dir=SKILLS) if skill.rules]


def _mark_for(*, rule: SkillRule) -> str:
    """Render the body mark exactly as code-review-rules writes it."""
    return f"*enforced_by: [{', '.join(rule.enforced_by)}]*"


def test_rule_mapping_matches_the_spec_table() -> None:
    """Every (skill, rule) pair in the tree carries exactly the codes of §9.1, and no pair is missing."""
    actual: dict[tuple[str, str], tuple[str, ...]] = {
        (s.name, r.id): r.enforced_by for s in _skills_with_rules() for r in s.rules
    }
    assert actual == EXPECTED_ENFORCEMENT


def test_every_shipped_verifier_code_proves_at_least_one_rule() -> None:
    """Each shipped verifier code appears on at least one rule, and no other verifier code appears."""
    used: set[str] = {code for skill in _skills_with_rules() for code in skill.verifier_codes()}
    assert used == SHIPPED_VERIFIER_CODES


def test_pending_and_meta_codes_are_never_listed() -> None:
    """DBOS001 (PENDING) and LNT000 (suppression meta-finding) never prove a rule."""
    codes: set[str] = {code for s in _skills_with_rules() for r in s.rules for code in r.enforced_by}
    assert {"DBOS001", "LNT000"}.isdisjoint(codes)


def test_code_review_rules_marks_equal_frontmatter() -> None:
    """Every enforced rule has its mark; every mark belongs to an enforced rule."""
    skill: Skill = next(s for s in _skills_with_rules() if s.name == "code-review-rules")
    body: str = (ROOT / skill.location).read_text(encoding="utf-8").split("\n---\n", 1)[1]
    expected: list[str] = sorted(_mark_for(rule=rule) for rule in skill.rules if rule.enforced_by)
    found: list[str] = sorted(
        line.strip() for line in body.splitlines() if line.strip().startswith("*enforced_by: [")
    )
    assert found == expected


def test_code_review_rules_splits_skip_and_todo_items() -> None:
    """The bundled skip/xfail/TODO item is split; the TODO part stays as its own item."""
    text: str = (SKILLS / "languages/python/code-review-rules/SKILL.md").read_text(encoding="utf-8")
    assert "`@pytest.mark.skip`, `xfail`, or `TODO`" not in text
    assert "No `TODO` in a test without an accompanying tracking comment" in text


def test_code_review_rules_keeps_uncovered_parts_as_review_items() -> None:
    """The parts no listed code proves stay as unmarked checklist items (§3.3, §10.2)."""
    text: str = (SKILLS / "languages/python/code-review-rules/SKILL.md").read_text(encoding="utf-8")
    for item in (
        "- [ ] Calls into third-party code with 2 or more arguments pass them by",
        "- [ ] `Any` is never used without a comment explaining why.",
        "- [ ] An application service not named `*AppService`, or one that inherits",
    ):
        assert item in text
    assert "ruff:ANN401" not in text


def test_review_covers_caching_and_user_decisions() -> None:
    """Spec 121.d.7 test 13: the shared review step has the five database items; Python review points to it."""
    review: str = (SKILLS / "design-and-analysis/review-feature-code/SKILL.md").read_text(encoding="utf-8")
    section: str = review.split("#### Database and caching (all stacks)\n", 1)[1].split("\n#### ", 1)[0]
    assert review.index("#### Universal Conventions (all stacks)") < review.index("#### Database and caching")
    for item in (
        "- [ ] **Caching is a stated decision.**",
        "- [ ] **BRIN fits the order of the rows.**",
        "- [ ] **The ClickHouse sort key fits the real queries.**",
        "- [ ] **Each accepted database finding is the user's decision.**",
        "- [ ] **The database baseline only shrinks.**",
    ):
        assert item in section, item
    python_rules: str = (SKILLS / "languages/python/code-review-rules/SKILL.md").read_text(encoding="utf-8")
    assert (
        "For a database code (`DB`, `CH` or `QRY`), also follow \"Database and caching\" in\n"
        "[review-feature-code](../../../design-and-analysis/review-feature-code/SKILL.md):\n"
        "the reason must be the user's own."
    ) in python_rules


def test_skills_with_verifier_codes_name_command_and_fallback() -> None:
    """A skill names the command and the by-hand fallback exactly when it lists a verifier code."""
    for skill in _skills_with_rules():
        text: str = (ROOT / skill.location).read_text(encoding="utf-8")
        has_line: bool = VERIFIER_LINE in text and "](../../../orchestration/language-evals/SKILL.md)" in text
        assert has_line == bool(skill.verifier_codes()), skill.location


def test_index_lists_codes_for_every_skill_with_codes() -> None:
    """B19: the committed INDEX.md carries the codes (regeneration itself is test_index_is_reproducible)."""
    index: str = (SKILLS / "INDEX.md").read_text(encoding="utf-8")
    assert index.count(" Enforced by: ") == 10
    assert (
        "Non-negotiable. Enforced by: verifier `KW001`; tools `pyright-strict`, `ruff:FBT001`, "
        "`ruff:FBT002`, `ruff:FBT003`, `ruff:ANN001`, `ruff:ANN002`, `ruff:ANN003`, `ruff:ANN201`, "
        "`ruff:ANN202`, `ruff:ANN204`, `ruff:ANN205`, `ruff:ANN206`, `ruff:RUF013`. "
        "Path: `skills/languages/python/named-arguments-and-type-hints/SKILL.md`"
    ) in index
