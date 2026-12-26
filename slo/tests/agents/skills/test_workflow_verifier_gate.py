"""Contract for the Language Evals step, its skill and its shipped shell block."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from src.agents.skills.registry import Skill, SkillRegistry

ROOT: Path = Path(__file__).resolve().parents[3]
SKILLS: Path = ROOT / "skills"
SKILL: Path = SKILLS / "orchestration/language-evals/SKILL.md"
CANONICAL: Path = SKILLS / "orchestration/workflows/code-test-review.md"
GITLAB: Path = SKILLS / "orchestration/workflows/gitlab-code-test-review.md"
REVIEW_RULES: Path = SKILLS / "languages/python/code-review-rules/SKILL.md"
VERIFIERS: tuple[str, ...] = (
    "slo-python-verifier",
    "slo-golang-verifier",
    "slo-typescript-verifier",
    "slo-javascript-verifier",
)
CONTINUE_LINE: str = "Language evals: continue to the next step"
FINDINGS_LINE: str = "Language evals: findings, return to Step 1"
BLOCKED_LINE: str = "Language evals: blocked, stop and report"
NOTHING_LINE: str = (
    "Language evals: nothing to evaluate (no changed files in a supported language), continue to the next step"
)
UNKNOWN_PREFIX: str = "Language evals: blocked (changed files unknown: "


def _section(*, text: str, heading: str) -> str:
    """Return one H2 section, from its heading to the next H2 heading."""
    start: int = text.index(heading)
    end: int = text.find("\n## ", start + 1)
    return text[start:] if end == -1 else text[start:end]


def _flat(text: str) -> str:
    """Collapse line wrapping so phrase checks ignore markdown reflow."""
    return " ".join(text.split())


def _read(path: Path) -> str:
    """Read one committed document."""
    return path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    argnames=("workflow", "names"),
    argvalues=(
        (CANONICAL, ("Code + Test Loop", "Language Evals", "Code Review", "Completion Check")),
        (
            GITLAB,
            (
                "Code + Test Loop",
                "Language Evals",
                "Code Review",
                "Completion Check",
                "Create MR and Advance to Code-Review",
                "Merge MR and Close Issue",
            ),
        ),
    ),
)
def test_workflow_steps_are_ordered_and_numbered(workflow: Path, names: tuple[str, ...]) -> None:
    """WHEN a workflow is read THEN Language Evals is Step 2 and later steps are renumbered."""
    text: str = _read(workflow)
    headings: list[str] = re.findall(r"^## (Step \d+ — .+)$", text, flags=re.MULTILINE)
    assert headings == [f"Step {number} — {name}" for number, name in enumerate(names, start=1)]
    table: str = _section(text=text, heading="## Skills used in this workflow")
    for number, name in enumerate(names[:4], start=1):
        assert f"| {number} — {name} |" in table


def test_gitlab_later_step_references_are_renumbered() -> None:
    """WHEN the GitLab variant names a later step THEN it uses the new numbers."""
    text: str = _read(GITLAB)
    for phrase in (
        "used in Steps 5 and 6",
        "PAUSE — MANDATORY before Step 6",
        "**Step 6 is always gated**",
        "In-Progress → Code-Review  (step 5)",
        "Code-Review → Closed  (step 6)",
        "### 5a —",
        "### 6a —",
        "`ship-feature` (Step 9–10)",
    ):
        assert phrase in text, phrase
    assert "4a —" not in text


def test_each_workflow_step_links_the_skill_without_repeating_it() -> None:
    """WHEN Step 2 is read THEN it points to the skill and holds no shell or executable rules."""
    for workflow in (CANONICAL, GITLAB):
        step: str = _section(text=_read(workflow), heading="## Step 2 — Language Evals")
        assert "](../language-evals/SKILL.md)" in step
        assert "```" not in step
        assert "-verifier" not in step


def test_skill_links_resolve_and_the_block_has_one_owner() -> None:
    """WHEN a link to the skill is followed THEN it reaches the one owner of the procedure."""
    targets: list[Path] = []
    owners: list[Path] = []
    for path in sorted(SKILLS.rglob("*.md")):
        text: str = _read(path)
        targets += [
            (path.parent / match).resolve()
            for match in re.findall(r"\]\(([^()\s]*language-evals/SKILL\.md)\)", text)
        ]
        if 'files+=("$path")' in text or "command -v slo-" in text:
            owners.append(path)
        assert "python-verifier-gate" not in text, path
        assert "Python verifier gate" not in text, path
    assert len(targets) >= 12
    assert set(targets) == {SKILL.resolve()}
    assert owners == [SKILL]


def test_skill_is_registered_and_indexed() -> None:
    """WHEN skills are discovered THEN language-evals is an orchestration skill in the index."""
    skill: Skill = next(s for s in SkillRegistry.load(skills_dir=SKILLS) if s.name == "language-evals")
    assert skill.location.endswith("orchestration/language-evals/SKILL.md")
    assert "group: orchestration\n" in _read(SKILL)
    assert "skills/orchestration/language-evals/SKILL.md" in _read(SKILLS / "INDEX.md")


def test_skill_states_the_rules() -> None:
    """WHEN an orchestrator reads the skill THEN every outcome and duty is stated."""
    text: str = _flat(_read(SKILL))
    for phrase in (
        *VERIFIERS,
        "Only `slo-python-verifier` exists today",
        "`slo-golang-verifier not present, evals skipped`",
        "not a failure, a blocker, a retry or a question to the user",
        "Do not install it",
        "Never report it as passed",
        "final summary",
        "the working directory the Code + Test agent edited",
        "never your own checkout",
        "starts the next workflow turn",
        "it ran in the wrong folder: blocked, not skipped",
        "When one language is blocked and another has findings, stop and report both",
        'pipx install "git+https://gitlab.com/slostack/slo-verifier.git@vX.Y.Z#subdirectory=python"',
        "read access to the private repository",
        "slo-python-verifier verify src tests",
        "pass_filenames: false",
        "Exit 1 or 2 blocks the merge",
    ):
        assert phrase in text, phrase
    assert "URL to confirm" not in text


def test_no_skill_text_says_a_missing_verifier_blocks() -> None:
    """WHEN any skill or the README is read THEN a missing verifier is never a blocker or an install task."""
    for path in (*sorted(SKILLS.rglob("*.md")), ROOT / "README.md"):
        for sentence in re.split(r"(?<=[.;])\s+|\n\s*\n|\n(?=[|\-#])", _read(path)):
            flat: str = _flat(sentence).lower()
            if "verifier" in flat and re.search(r"missing|not installed|not present", flat):
                assert not re.search(r"\bblock(s|ed)\b", flat), (path, flat)
        if path.suffix == ".md" and path != ROOT / "README.md":
            assert "slo install slo-python-verifier" not in _read(path), path


@pytest.mark.parametrize(
    argnames=("relative", "phrase"),
    argvalues=(
        ("skills/design-and-analysis/implement-feature-request/SKILL.md", "→ `language-evals` →"),
        (
            "skills/orchestration/headless-orchestration/SKILL.md",
            "Language Evals results: <insert result lines>",
        ),
        (
            "skills/orchestration/headless-orchestration/SKILL.md",
            "run Language Evals yourself, not as a child",
        ),
        ("skills/orchestration/workflows/code-test-review.md", "running Step 2 again before the review"),
        ("SLO.md", "skips the language-evals, review and completion-check steps"),
    ),
)
def test_other_stage_lists_include_language_evals(relative: str, phrase: str) -> None:
    """WHEN another document lists the workflow's stages THEN Language Evals is not left out."""
    assert phrase in _flat(_read(ROOT / relative))


def test_coding_roles_no_longer_run_the_verifier() -> None:
    """WHEN Step 1 or the coding loop is read THEN neither asks for a verifier run or result."""
    step_one: str = _section(text=_read(CANONICAL), heading="## Step 1 — Code + Test Loop")
    gitlab_one: str = _section(text=_read(GITLAB), heading="## Step 1 — Code + Test Loop")
    loop: str = _read(SKILLS / "coding/code-test-loop/SKILL.md")
    for text in (step_one, gitlab_one, loop):
        assert "verifier" not in text.lower()


def test_review_rules_live_in_code_review_rules_only() -> None:
    """WHEN the reviewer works THEN the Python skip and suppression rules have one owner, linked from Step 3."""
    rules: str = _flat(_read(REVIEW_RULES))
    for phrase in (
        "Step 2 Language Evals result",
        "Do not run the verifier again",
        "or there is no Step 2 result (a review outside the workflow), check every checklist item by hand",
        "every code in its `enforced_by` is proven for that file",
        "is proven for a changed file only when the evals passed, the code is enabled for the project",
        "is inside that code's scope",
        "check table of the verifier's README",
        "no option that switches those reports off",
        "only when the project's CI runs that tool with that code enabled and configured",
        "`[KW001, pyright-strict]` is skipped for a file only when KW001 is proven for that file",
        "and every listed tool code is proven",
        "a vague or false reason is a Blocker",
        "git -c core.quotePath=false diff --relative -U0",
    ):
        assert phrase in rules, phrase
    assert "Until `enforced_by` marks exist" not in rules
    for workflow in (CANONICAL, GITLAB):
        step: str = _section(text=_read(workflow), heading="## Step 3 — Code Review")
        assert "languages/python/code-review-rules/SKILL.md#language-evals-and-the-review" in step
        assert "# slo: ignore" not in _read(workflow)
    assert "## Language Evals and the review" in _read(REVIEW_RULES)


def test_no_verifier_agent_tool() -> None:
    """WHEN agents need the verifier THEN they use bash; slo ships no verifier tool."""
    tool_files: list[Path] = sorted((ROOT / "src/agents/tools").rglob("*.py"))
    assert tool_files
    assert not [path for path in tool_files if "slo-python-verifier" in path.read_text(encoding="utf-8")]


SYSTEM_PATH: str = "/usr/local/bin:/usr/bin:/bin"
STUB: str = """#!/bin/sh
name=$(basename "$0")
if [ "$1" = "--version" ]; then echo "$name 0.0.0-stub"; exit 0; fi
printf '%s\\n' "$@" > "$STUB_DIR/$name.args"
echo "{\\"stub\\": \\"$name\\"}"
echo "$name stderr summary" >&2
exit "$(cat "$STUB_DIR/$name.exit")"
"""


def _block() -> str:
    """Return the shipped bash block of the skill, unbound."""
    fence: str = "`" * 3
    blocks: list[str] = re.findall(fence + r"bash\n(.*?)" + fence, _read(SKILL), flags=re.DOTALL)
    assert blocks, "skill has no bash block"
    return blocks[0]


def _git(*, repo: Path, args: list[str]) -> None:
    """Run one git command in the test repository."""
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _run(*, repo: Path, main_branch: str = "main") -> subprocess.CompletedProcess[str]:
    """Run the shipped block with only the stub directory and system directories on PATH."""
    env: dict[str, str] = {
        "PATH": f"{repo.parent / 'bin'}:{SYSTEM_PATH}",
        "HOME": str(repo.parent),
        "LC_ALL": "C",
        "STUB_DIR": str(repo.parent),
    }
    return subprocess.run(
        ["bash", "-c", _block().replace("<main-branch>", main_branch)],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )


def _install_stub(*, repo: Path, name: str = "slo-python-verifier", exit_code: int = 0) -> None:
    """Put a recording stub verifier on PATH."""
    stub: Path = repo.parent / "bin" / name
    stub.write_text(STUB, encoding="utf-8")
    stub.chmod(0o755)
    (repo.parent / f"{name}.exit").write_text(str(exit_code), encoding="utf-8")


def _received(*, repo: Path, name: str = "slo-python-verifier") -> list[str] | None:
    """Return the stub's arguments, or None when it never ran."""
    args: Path = repo.parent / f"{name}.args"
    return args.read_text(encoding="utf-8").splitlines() if args.exists() else None


def _write(*, repo: Path, names: tuple[str, ...], content: str = "x = 2\n") -> None:
    """Edit or create files in the test repository."""
    for name in names:
        (repo / name).write_text(content, encoding="utf-8")


@pytest.fixture
def feature_repo(tmp_path: Path) -> Path:
    """A git project with three committed .py files and a README, on branch feature."""
    repo: Path = tmp_path / "project"
    (repo / "src").mkdir(parents=True)
    _git(repo=repo, args=["init", "-q", "-b", "main"])
    _git(repo=repo, args=["config", "user.email", "gate@example.invalid"])
    _git(repo=repo, args=["config", "user.name", "gate"])
    _write(
        repo=repo, names=("src/kept.py", "src/edited.py", "src/removed.py", "README.md"), content="x = 1\n"
    )
    _git(repo=repo, args=["add", "."])
    _git(repo=repo, args=["commit", "-q", "-m", "base"])
    _git(repo=repo, args=["checkout", "-q", "-b", "feature"])
    (tmp_path / "bin").mkdir()
    return repo


@pytest.mark.parametrize(
    argnames=("changed", "verifier"),
    argvalues=tuple(zip(("src/edited.py", "src/a.go", "src/a.ts", "src/a.js"), VERIFIERS, strict=True)),
)
def test_missing_verifier_is_skipped_not_failed(feature_repo: Path, changed: str, verifier: str) -> None:
    """WHEN the language's verifier is absent THEN the block prints the exact skip line and succeeds."""
    assert shutil.which(verifier, path=f"{feature_repo.parent / 'bin'}:{SYSTEM_PATH}") is None
    _write(repo=feature_repo, names=(changed,))
    completed = _run(repo=feature_repo)
    assert completed.returncode == 0
    assert completed.stdout.splitlines() == [f"{verifier} not present, evals skipped", CONTINUE_LINE]


@pytest.mark.parametrize(
    argnames=("exit_code", "result", "overall"),
    argvalues=(
        (0, "slo-python-verifier: passed (exit 0)", CONTINUE_LINE),
        (1, "slo-python-verifier: findings (exit 1), listed above", FINDINGS_LINE),
        (2, "slo-python-verifier: blocked (exit 2: slo-python-verifier stderr summary)", BLOCKED_LINE),
        (139, "slo-python-verifier: blocked (exit 139: slo-python-verifier stderr summary)", BLOCKED_LINE),
    ),
)
def test_present_verifier_exit_codes(feature_repo: Path, exit_code: int, result: str, overall: str) -> None:
    """WHEN the verifier is present THEN its exit code sets the result and its output stays visible."""
    _install_stub(repo=feature_repo, exit_code=exit_code)
    _write(repo=feature_repo, names=("src/edited.py", "src/new_module.py", "README.md"))
    (feature_repo / "src/removed.py").unlink()
    completed = _run(repo=feature_repo)
    assert _received(repo=feature_repo) == [
        "verify",
        "--format",
        "json",
        "src/edited.py",
        "src/new_module.py",
    ]
    lines: list[str] = completed.stdout.splitlines()
    assert lines[-2:] == [result, overall]
    assert "slo-python-verifier 0.0.0-stub" in lines
    assert '{"stub": "slo-python-verifier"}' in lines
    assert "slo-python-verifier stderr summary" in completed.stderr


def test_every_extension_goes_to_its_own_verifier(feature_repo: Path) -> None:
    """WHEN all four languages changed THEN each verifier gets exactly its own files."""
    expected: dict[str, list[str]] = {
        "slo-python-verifier": ["a.py"],
        "slo-golang-verifier": ["a.go"],
        "slo-typescript-verifier": ["a.cts", "a.mts", "a.ts", "a.tsx"],
        "slo-javascript-verifier": ["a.cjs", "a.js", "a.jsx", "a.mjs"],
    }
    for name, files in expected.items():
        _install_stub(repo=feature_repo, name=name)
        _write(repo=feature_repo, names=tuple(files))
    _run(repo=feature_repo)
    for name, files in expected.items():
        assert _received(repo=feature_repo, name=name) == ["verify", "--format", "json", *files], name


def test_one_absent_verifier_does_not_stop_the_present_one(feature_repo: Path) -> None:
    """WHEN Go has no verifier and Python has one THEN Python still runs, with only its own files."""
    _install_stub(repo=feature_repo)
    _write(repo=feature_repo, names=("src/edited.py", "src/a.go"))
    completed = _run(repo=feature_repo)
    assert _received(repo=feature_repo) == ["verify", "--format", "json", "src/edited.py"]
    assert "slo-golang-verifier not present, evals skipped" in completed.stdout.splitlines()
    assert "slo-python-verifier: passed (exit 0)" in completed.stdout.splitlines()


@pytest.mark.parametrize(argnames=("first", "overall"), argvalues=((1, FINDINGS_LINE), (2, BLOCKED_LINE)))
def test_later_languages_run_after_findings_or_blocked(feature_repo: Path, first: int, overall: str) -> None:
    """WHEN an earlier language fails THEN later ones still run AND the worst outcome wins."""
    _install_stub(repo=feature_repo, exit_code=first)
    _install_stub(repo=feature_repo, name="slo-golang-verifier", exit_code=1)
    _install_stub(repo=feature_repo, name="slo-typescript-verifier", exit_code=0)
    _write(repo=feature_repo, names=("src/edited.py", "src/a.go", "src/a.ts"))
    completed = _run(repo=feature_repo)
    assert _received(repo=feature_repo, name="slo-typescript-verifier") is not None
    assert completed.stdout.splitlines()[-1] == overall


def test_no_supported_files_means_nothing_to_evaluate(feature_repo: Path) -> None:
    """WHEN only other files changed or a .py file was deleted THEN there is nothing to evaluate."""
    _install_stub(repo=feature_repo)
    _write(repo=feature_repo, names=("README.md",))
    (feature_repo / "src/removed.py").unlink()
    completed = _run(repo=feature_repo)
    assert completed.stdout.splitlines() == [NOTHING_LINE]
    assert _received(repo=feature_repo) is None


def _assert_unknown(*, repo: Path, completed: subprocess.CompletedProcess[str], reason: str) -> None:
    """A failed listing is blocked: not a skip, not nothing to evaluate, and no verifier run."""
    assert completed.stdout.startswith(UNKNOWN_PREFIX + reason)
    assert len(completed.stdout.splitlines()) == 1
    assert "skipped" not in completed.stdout and "nothing to evaluate" not in completed.stdout
    assert _received(repo=repo) is None


def test_blocked_when_main_branch_is_missing(feature_repo: Path) -> None:
    """WHEN the named main branch does not exist THEN the changed files are unknown."""
    _install_stub(repo=feature_repo)
    _write(repo=feature_repo, names=("src/edited.py",))
    completed = _run(repo=feature_repo, main_branch="no-such-branch")
    _assert_unknown(repo=feature_repo, completed=completed, reason="no merge-base with no-such-branch: ")


def test_blocked_on_the_main_branch(feature_repo: Path) -> None:
    """WHEN the block runs on the main branch itself THEN the changed files are unknown."""
    _install_stub(repo=feature_repo)
    _git(repo=feature_repo, args=["checkout", "-q", "main"])
    _write(repo=feature_repo, names=("src/edited.py",))
    _git(repo=feature_repo, args=["commit", "-q", "-am", "edit on main"])
    completed = _run(repo=feature_repo)
    _assert_unknown(repo=feature_repo, completed=completed, reason="on main, not a feature branch: ")


def test_blocked_when_git_cannot_list_files(feature_repo: Path) -> None:
    """WHEN git finds the merge-base but cannot list files (corrupt index) THEN it is blocked."""
    _install_stub(repo=feature_repo)
    _write(repo=feature_repo, names=("src/edited.py",))
    _write(repo=feature_repo, names=(".git/index",), content="garbage")
    completed = _run(repo=feature_repo)
    _assert_unknown(repo=feature_repo, completed=completed, reason="git listing failed: ")


def test_block_runs_on_bash_3_2() -> None:
    """WHEN the block runs under macOS /bin/bash (3.2) THEN it uses no bash-4-only syntax."""
    block: str = _block()
    for bash_four_only in ("mapfile", "readarray", "declare -A", ",,}", "^^}", "&>>", "|&"):
        assert bash_four_only not in block, bash_four_only
    assert "read -r -d ''" in block


def test_block_passes_paths_with_spaces_and_quotes(feature_repo: Path) -> None:
    """WHEN changed paths contain spaces, quotes and non-ASCII letters
    THEN the verifier gets each path byte for byte, unquoted and unsplit
    """
    _install_stub(repo=feature_repo)
    quoted: str = 'src/my dir/it\'s "q".py'
    accented: str = "src/naïve módulo.py"
    (feature_repo / "src/my dir").mkdir()
    _write(repo=feature_repo, names=(quoted,), content="z = 1\n")
    _git(repo=feature_repo, args=["add", quoted])
    _git(repo=feature_repo, args=["commit", "-q", "-m", "quoted"])
    _write(repo=feature_repo, names=(quoted, accented))
    _run(repo=feature_repo)
    assert _received(repo=feature_repo) == ["verify", "--format", "json", quoted, accented]


def _configure(*, repo: Path, verifiers: tuple[str, ...]) -> None:
    """Write a .slo/verify.toml with one [[database.source]] for each verifier name."""
    sources: list[str] = [
        f'[[database.source]]\nname = "{name}_db"\nsystem = "postgresql"\nverifier = "{name}"\n'
        f'migration = "filename"\npaths = ["db/*.sql"]\n'
        for name in verifiers
    ]
    (repo / ".slo").mkdir(exist_ok=True)
    (repo / ".slo/verify.toml").write_text("[database]\n\n" + "\n".join(sources), encoding="utf-8")


def test_sql_only_change_reaches_the_named_verifier(feature_repo: Path) -> None:
    """WHEN only a .sql file changed and a source names python THEN the Python verifier gets exactly that path."""
    _configure(repo=feature_repo, verifiers=("python",))
    _install_stub(repo=feature_repo, exit_code=1)
    (feature_repo / "db").mkdir()
    _write(repo=feature_repo, names=("db/0042.sql",), content="CREATE TABLE t (id int);\n")
    completed = _run(repo=feature_repo)
    assert _received(repo=feature_repo) == ["verify", "--format", "json", "db/0042.sql"]
    assert completed.stdout.splitlines()[-1] == FINDINGS_LINE


@pytest.mark.parametrize(
    argnames=("newline", "indent"), argvalues=(("\r\n", ""), ("\n", "  ")), ids=("crlf", "indented")
)
def test_sql_is_sent_for_crlf_and_indented_config(feature_repo: Path, newline: str, indent: str) -> None:
    """WHEN the config has CRLF line ends or indented lines THEN its source is still seen."""
    _configure(repo=feature_repo, verifiers=("python",))
    config: Path = feature_repo / ".slo/verify.toml"
    lines: list[str] = config.read_text(encoding="utf-8").splitlines()
    config.write_bytes("".join(f"{indent}{line}{newline}" for line in lines).encode())
    _install_stub(repo=feature_repo)
    _write(repo=feature_repo, names=("b.sql",))
    _run(repo=feature_repo)
    assert _received(repo=feature_repo) == ["verify", "--format", "json", "b.sql"]


def test_prisma_file_reaches_the_named_verifier(feature_repo: Path) -> None:
    """WHEN schema.prisma changed and a source names typescript THEN only the TypeScript verifier gets it."""
    _configure(repo=feature_repo, verifiers=("typescript",))
    for name in VERIFIERS:
        _install_stub(repo=feature_repo, name=name)
    _write(repo=feature_repo, names=("schema.prisma",), content="model User { id Int @id }\n")
    completed = _run(repo=feature_repo)
    assert _received(repo=feature_repo, name="slo-typescript-verifier") == [
        "verify",
        "--format",
        "json",
        "schema.prisma",
    ]
    for name in ("slo-python-verifier", "slo-golang-verifier", "slo-javascript-verifier"):
        assert _received(repo=feature_repo, name=name) is None, name
    assert completed.stdout.splitlines()[-1] == CONTINUE_LINE


def test_sql_and_source_files_share_one_run(feature_repo: Path) -> None:
    """WHEN a .py and a .sql file changed THEN both arrive in one verifier call."""
    _configure(repo=feature_repo, verifiers=("python",))
    _install_stub(repo=feature_repo)
    _write(repo=feature_repo, names=("a.py", "b.sql"))
    completed = _run(repo=feature_repo)
    assert _received(repo=feature_repo) == ["verify", "--format", "json", "a.py", "b.sql"]
    assert completed.stdout.splitlines().count("slo-python-verifier: passed (exit 0)") == 1


def test_sql_reaches_every_named_verifier(feature_repo: Path) -> None:
    """WHEN Python and Go sources exist THEN both get the .sql file AND TypeScript does not run."""
    _configure(repo=feature_repo, verifiers=("python", "golang"))
    for name in VERIFIERS:
        _install_stub(repo=feature_repo, name=name)
    _write(repo=feature_repo, names=("b.sql",))
    _run(repo=feature_repo)
    for name in ("slo-python-verifier", "slo-golang-verifier"):
        assert _received(repo=feature_repo, name=name) == ["verify", "--format", "json", "b.sql"], name
    for name in ("slo-typescript-verifier", "slo-javascript-verifier"):
        assert _received(repo=feature_repo, name=name) is None, name


def test_sql_path_with_spaces_and_quotes_is_unchanged(feature_repo: Path) -> None:
    """WHEN a .sql path has spaces, quotes and non-ASCII letters THEN it arrives byte for byte."""
    _configure(repo=feature_repo, verifiers=("python",))
    _install_stub(repo=feature_repo)
    quoted: str = 'db/my dir/it\'s "naïve".sql'
    (feature_repo / "db/my dir").mkdir(parents=True)
    _write(repo=feature_repo, names=(quoted,))
    _run(repo=feature_repo)
    assert _received(repo=feature_repo) == ["verify", "--format", "json", quoted]


@pytest.mark.parametrize(
    argnames="config",
    argvalues=(
        None,
        '[python]\nenabled = ["KW001"]\n',
        '[database]\n\n# [[database.source]]\n# name = "app"\n# verifier = "python"\n',
        '# [[database.source]]\nverifier = "python"\n',
        '[[database.source]]\n# verifier = "python"\n',
    ),
    ids=(
        "no-config",
        "python-table-only",
        "commented-out-source",
        "commented-out-header",
        "commented-out-verifier",
    ),
)
def test_sql_without_a_database_source_is_ignored(feature_repo: Path, config: str | None) -> None:
    """WHEN no [[database.source]] is configured THEN .sql and .prisma files are left out as today."""
    if config is not None:
        (feature_repo / ".slo").mkdir()
        (feature_repo / ".slo/verify.toml").write_text(config, encoding="utf-8")
    _install_stub(repo=feature_repo)
    _write(repo=feature_repo, names=("b.sql", "schema.prisma"))
    completed = _run(repo=feature_repo)
    assert completed.stdout.splitlines() == [NOTHING_LINE]
    assert completed.stderr == ""
    assert _received(repo=feature_repo) is None


def test_verifier_key_without_a_source_is_ignored(feature_repo: Path) -> None:
    """WHEN a verifier = "python" line exists without a [[database.source]] THEN nothing changes."""
    (feature_repo / ".slo").mkdir()
    (feature_repo / ".slo/verify.toml").write_text('[tool]\nverifier = "python"\n', encoding="utf-8")
    _install_stub(repo=feature_repo)
    _write(repo=feature_repo, names=("b.sql",))
    completed = _run(repo=feature_repo)
    assert completed.stdout.splitlines() == [NOTHING_LINE]
    assert _received(repo=feature_repo) is None


def test_blocked_sql_run_wins_over_findings(feature_repo: Path) -> None:
    """WHEN Go exits 2 on a .sql file and Python exits 1 THEN the last line is blocked."""
    _configure(repo=feature_repo, verifiers=("python", "golang"))
    _install_stub(repo=feature_repo, exit_code=1)
    _install_stub(repo=feature_repo, name="slo-golang-verifier", exit_code=2)
    _write(repo=feature_repo, names=("b.sql",))
    completed = _run(repo=feature_repo)
    assert _received(repo=feature_repo, name="slo-golang-verifier") == ["verify", "--format", "json", "b.sql"]
    assert completed.stdout.splitlines()[-1] == BLOCKED_LINE


def test_database_findings_wait_for_the_user() -> None:
    """WHEN the skill is read THEN database findings are the user's decision, never the agent's."""
    skill: str = _read(SKILL)
    assert "### Database findings" in skill
    assert skill.index("### Database findings") < skill.index("### CI and pre-commit")
    text: str = _flat(skill)
    for phrase in (
        "Ordinary findings return to Step 1 to be fixed.",
        "Database findings follow [Database findings](#database-findings).",
        "otherwise ordinary findings return to Step 1 and database findings wait for the user; otherwise continue.",
        "A database finding has a code that starts with `DB`, `CH` or `QRY`.",
        "An `LNT000` whose message names one of these codes belongs to the same finding.",
        "Ask: fix the design, or accept it with your reason?",
        "Without a reason, ask for one.",
        "If the finding is still there, show it and ask again. Do not try another fix.",
        "Report each database finding as `awaiting the user's decision` and stop the workflow.",
        "This is not a pass and not a completed run.",
        "When both kinds are present, ask about the database findings first",
        "With no user, send only the ordinary findings.",
        "When only database findings are left, do not return to Step 1, whatever the last line says.",
        "With no user to ask, or no answer, change nothing.",
        "Never choose a new key, index, table or query shape on your own.",
        "Never write a reason yourself.",
        "Never run `--write-baseline` or edit a baseline file",
        "- <path>:<line> <CODE> accepted: \"<the user's reason>\"",
    ):
        assert phrase in text, phrase
    assert "otherwise any findings return to Step 1" not in text


def test_partition_key_needs_a_yes() -> None:
    """WHEN the skill is read THEN partition_key is switched on only after a clear yes from the user."""
    text: str = _flat(_read(SKILL))
    for phrase in (
        "Before you set `partition_key = true` under `[database]`, ask the user",
        "wait for a clear yes",
        "With no user, leave it off and say so in the final summary.",
    ):
        assert phrase in text, phrase


@pytest.mark.parametrize(
    argnames=("workflow", "phrases"),
    argvalues=(
        (
            CANONICAL,
            (
                "the result lines the skill prints and the user's database decisions, carried into Step 3 and "
                "the final summary.",
                "Language Evals result is to continue (passed, skipped or nothing to evaluate), with no database "
                "finding awaiting a decision.",
                "ordinary findings return to Step 1, database findings wait for the user",
            ),
        ),
        (
            GITLAB,
            (
                "Language Evals result is to continue, with no database finding awaiting a decision.",
                "return to Step 1 on ordinary findings, wait for the user on database findings",
            ),
        ),
    ),
)
def test_undecided_database_finding_is_not_ready(workflow: Path, phrases: tuple[str, ...]) -> None:
    """WHEN a workflow is read THEN an undecided database finding stops it before Step 3."""
    text: str = _read(workflow)
    step: str = _flat(_section(text=text, heading="## Step 2 — Language Evals"))
    assert (
        "**READY condition:** the skill's overall result is to continue. Ordinary findings return to Step 1; "
        "a blocked result stops the workflow. Database findings wait for the user's decision, as the skill "
        "describes. With no user to ask, the workflow stops here as `awaiting the user's decision`. That is "
        "not READY, and Step 3 does not start."
    ) in step
    for phrase in phrases:
        assert phrase in _flat(text), phrase
