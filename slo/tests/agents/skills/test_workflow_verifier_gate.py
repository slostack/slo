"""Contract for the Python verifier gate in the implementation workflows (spec 121.a.3)."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT: Path = Path(__file__).resolve().parents[3]
SKILLS: Path = ROOT / "skills"
CANONICAL: Path = SKILLS / "orchestration/workflows/code-test-review.md"
GATE_ANCHOR: str = "code-test-review.md#python-verifier-gate"
PASSED_LINE: str = "slo-python-verifier: 0 finding(s)"
NOT_INSTALLED_LINE: str = "slo-python-verifier: blocked (not installed; run: slo install slo-python-verifier)"
SKIPPED_LINE: str = "slo-python-verifier: skipped (no changed .py files)"
UNKNOWN_PREFIX: str = "slo-python-verifier: blocked (changed files unknown: "
ORCHESTRATOR_MISMATCH_LINE: str = (
    "slo-python-verifier: blocked (orchestrator saw no changed .py files; child reported changed .py files)"
)


def _section(*, text: str, heading: str) -> str:
    """Return one H2 section, from its heading to the next H2 heading."""
    start: int = text.index(heading)
    end: int = text.find("\n## ", start + 1)
    return text[start:] if end == -1 else text[start:end]


def _flat(text: str) -> str:
    """Collapse line wrapping so phrase checks ignore markdown reflow."""
    return " ".join(text.split())


def _gate_section() -> str:
    """Return the canonical gate section."""
    return _section(text=CANONICAL.read_text(encoding="utf-8"), heading="## Python verifier gate")


def test_gate_section_sits_before_the_steps() -> None:
    """WHEN the canonical workflow is read THEN the gate precedes the steps that use it."""
    text: str = CANONICAL.read_text(encoding="utf-8")
    assert (
        text.index("## Acceptance contract") < text.index("## Python verifier gate") < text.index("## Steps")
    )


def test_gate_section_defines_the_run() -> None:
    """WHEN an agent reads the gate THEN it has every command, run through bash."""
    gate: str = _flat(_gate_section())
    for phrase in (
        "bash tool",
        "no verifier agent tool",
        "git merge-base HEAD <main-branch>",
        "git diff -z --name-only --relative --diff-filter=d",
        "git ls-files -z --others --exclude-standard",
        "command -v slo-python-verifier",
        "slo-python-verifier --version",
        "slo-python-verifier verify --format json",
    ):
        assert phrase in gate, phrase


def test_gate_section_defines_every_outcome() -> None:
    """WHEN the verifier is missing or exits 2 THEN Python is blocked, never passed."""
    gate: str = _flat(_gate_section())
    for phrase in (
        PASSED_LINE,
        "slo-python-verifier: <N> finding(s)",
        NOT_INSTALLED_LINE,
        "slo-python-verifier: blocked (exit <code>",
        SKIPPED_LINE,
        "blocked, never passed",
        UNKNOWN_PREFIX,
        ORCHESTRATOR_MISMATCH_LINE,
        "blocked, never skipped",
    ):
        assert phrase in gate, phrase


def test_gate_section_assigns_each_role() -> None:
    """WHEN each role reads the gate THEN its order, distrust and Blocker rules are explicit."""
    gate: str = _flat(_gate_section())
    for phrase in (
        "Python verifier → type checker → tests",
        "does not trust the child's line",
        "runs the gate itself in the child's working directory",
        "never in its own checkout",
        "skipped is accepted only when the child's report lists no changed .py files",
        "starts the next workflow turn",
        "Every finding is a Blocker",
        "--format json",
        "`code-review-rules` §1.1",
        "type-hint items still apply",
        "# slo: ignore[",
        "keyword-only-signature part",
        "`Changed files:` line",
        "in the same working directory as the orchestrator's re-run",
        "every code in its `enforced_by` is proven for that file",
        "is proven for a changed file only when the gate passed, the code is enabled for the project",
        "is inside that code's scope",
        "check table of the verifier's README",
        "no option that switches those reports off",
        "only when the project's CI runs that tool with that code enabled and configured",
        "`[KW001, pyright-strict]` is skipped for a file only when KW001 is proven for that file",
        "and every listed tool code is proven",
    ):
        assert phrase in gate, phrase


def test_gate_section_documents_ci_and_pre_commit() -> None:
    """WHEN CI adopts the gate THEN it installs without slo and checks the whole project."""
    gate: str = _flat(_gate_section())
    for phrase in (
        "slo-python-verifier verify src tests",
        'pipx install "git+',
        "#subdirectory=python",
        "pass_filenames: false",
        "Exit 1 or 2 blocks the merge",
    ):
        assert phrase in gate, phrase


def test_steps_link_the_gate() -> None:
    """WHEN Step 1 or Step 2 is read alone THEN it still leads to the gate."""
    text: str = CANONICAL.read_text(encoding="utf-8")
    step_one: str = _flat(_section(text=text, heading="## Step 1 — Code + Test Loop"))
    step_two: str = _flat(_section(text=text, heading="## Step 2 — Code Review"))
    assert "#python-verifier-gate" in step_one and PASSED_LINE in step_one
    assert "#python-verifier-gate" in step_two and "Blocker" in step_two


@pytest.mark.parametrize(
    argnames=("relative", "role_phrase"),
    argvalues=(
        (
            "orchestration/workflows/gitlab-code-test-review.md",
            "orchestrator re-runs `slo-python-verifier` itself",
        ),
        ("design-and-analysis/code-test-review/SKILL.md", "slo install slo-python-verifier"),
        ("orchestration/workflows/SKILL.md", "blocked, never passed"),
        ("orchestration/workflows/SKILL.md", "in the child's working directory"),
        ("orchestration/headless-orchestration/SKILL.md", "slo install slo-python-verifier"),
        ("orchestration/headless-orchestration/SKILL.md", "child's working directory"),
        ("coding/code-test-loop/SKILL.md", "then the type checker, then the tests"),
    ),
)
def test_implementation_workflows_link_the_gate(relative: str, role_phrase: str) -> None:
    """WHEN any implementation workflow is loaded THEN it names the verifier and links the gate."""
    text: str = _flat((SKILLS / relative).read_text(encoding="utf-8"))
    for phrase in ("slo-python-verifier", GATE_ANCHOR, role_phrase):
        assert phrase in text, (relative, phrase)


def test_gate_links_resolve_and_procedure_has_one_owner() -> None:
    """WHEN a link to the gate is followed THEN it reaches the one canonical procedure."""
    markdown_link = re.compile(r"\]\(([^()\s]*code-test-review\.md)#python-verifier-gate\)")
    code_path = re.compile(r"`(skills/[^`\s]*code-test-review\.md)#python-verifier-gate`")
    targets: list[Path] = []
    owners: list[Path] = []
    for path in sorted(SKILLS.rglob("*.md")):
        text: str = path.read_text(encoding="utf-8")
        targets += [(path.parent / match).resolve() for match in markdown_link.findall(text)]
        targets += [(ROOT / match).resolve() for match in code_path.findall(text)]
        if 'changed+=("$path")' in text:
            owners.append(path)
    assert len(targets) >= 6
    assert set(targets) == {CANONICAL.resolve()}
    assert owners == [CANONICAL]


def test_no_verifier_agent_tool() -> None:
    """WHEN agents need the verifier THEN they use bash; slo ships no verifier tool."""
    tool_files: list[Path] = sorted((ROOT / "src/agents/tools").rglob("*.py"))
    assert tool_files
    assert not [path for path in tool_files if "slo-python-verifier" in path.read_text(encoding="utf-8")]


SYSTEM_PATH: str = "/usr/local/bin:/usr/bin:/bin"
STUB: str = """#!/bin/sh
if [ "$1" = "--version" ]; then echo "slo-python-verifier 0.0.0-stub"; exit 0; fi
printf '%s\\n' "$@" > "$STUB_ARGS"
exit "$STUB_EXIT"
"""


def _gate_block() -> str:
    """Return the first bash block of the shipped gate, unbound."""
    fence: str = "`" * 3
    match: re.Match[str] | None = re.search(fence + r"bash\n(.*?)" + fence, _gate_section(), flags=re.DOTALL)
    assert match is not None, "gate section has no bash block"
    return match.group(1)


def _gate_script(*, main_branch: str) -> str:
    """Return the shipped gate block bound to one main-branch name."""
    return _gate_block().replace("<main-branch>", main_branch)


def _git(*, repo: Path, args: list[str]) -> None:
    """Run one git command in the test repository."""
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _run_gate(*, repo: Path, bin_dir: Path, stub_exit: int, main_branch: str = "main") -> str:
    """Run the shipped gate with only bin_dir and system directories on PATH; return stdout."""
    env: dict[str, str] = {
        "PATH": f"{bin_dir}:{SYSTEM_PATH}",
        "HOME": str(repo.parent),
        "LC_ALL": "C",
        "STUB_ARGS": str(repo.parent / "stub_args.txt"),
        "STUB_EXIT": str(stub_exit),
    }
    completed = subprocess.run(
        ["bash", "-c", _gate_script(main_branch=main_branch)],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    return completed.stdout


@pytest.fixture
def feature_repo(tmp_path: Path) -> Path:
    """A git project with three committed .py files and a README, on branch feature."""
    repo: Path = tmp_path / "project"
    (repo / "src").mkdir(parents=True)
    _git(repo=repo, args=["init", "-q", "-b", "main"])
    _git(repo=repo, args=["config", "user.email", "gate@example.invalid"])
    _git(repo=repo, args=["config", "user.name", "gate"])
    for name in ("src/kept.py", "src/edited.py", "src/removed.py", "README.md"):
        (repo / name).write_text("x = 1\n", encoding="utf-8")
    _git(repo=repo, args=["add", "."])
    _git(repo=repo, args=["commit", "-q", "-m", "base"])
    _git(repo=repo, args=["checkout", "-q", "-b", "feature"])
    (tmp_path / "bin").mkdir()
    return repo


def _install_stub(*, bin_dir: Path) -> None:
    """Put the recording stub on PATH as slo-python-verifier."""
    stub: Path = bin_dir / "slo-python-verifier"
    stub.write_text(STUB, encoding="utf-8")
    stub.chmod(0o755)


def test_gate_run_reports_blocked_when_verifier_missing(feature_repo: Path) -> None:
    """WHEN a .py file changed AND the verifier is not installed
    THEN the gate prints the blocked line with the install command
    AND it never prints the passed line
    """
    assert shutil.which("slo-python-verifier", path=f"{feature_repo.parent / 'bin'}:{SYSTEM_PATH}") is None
    (feature_repo / "src/edited.py").write_text("x = 2\n", encoding="utf-8")
    output: str = _run_gate(repo=feature_repo, bin_dir=feature_repo.parent / "bin", stub_exit=0)
    assert NOT_INSTALLED_LINE in output
    assert PASSED_LINE not in output


def test_gate_run_skips_without_python_changes(feature_repo: Path) -> None:
    """WHEN only a non-Python file changed THEN the gate prints skipped AND never calls the verifier."""
    _install_stub(bin_dir=feature_repo.parent / "bin")
    (feature_repo / "README.md").write_text("changed\n", encoding="utf-8")
    output: str = _run_gate(repo=feature_repo, bin_dir=feature_repo.parent / "bin", stub_exit=0)
    assert SKIPPED_LINE in output
    assert not (feature_repo.parent / "stub_args.txt").exists()


@pytest.mark.parametrize(argnames="stub_exit", argvalues=(0, 1, 2))
def test_gate_run_passes_only_changed_python_files(feature_repo: Path, stub_exit: int) -> None:
    """WHEN the branch edits, deletes and adds .py files and edits a README
    THEN the verifier gets verify --format json with only the edited and new .py paths
    AND the run reports the verifier's exit code for the outcome mapping
    """
    _install_stub(bin_dir=feature_repo.parent / "bin")
    (feature_repo / "src/edited.py").write_text("x = 2\n", encoding="utf-8")
    (feature_repo / "src/removed.py").unlink()
    (feature_repo / "src/new_module.py").write_text("y = 1\n", encoding="utf-8")
    (feature_repo / "README.md").write_text("changed\n", encoding="utf-8")
    output: str = _run_gate(repo=feature_repo, bin_dir=feature_repo.parent / "bin", stub_exit=stub_exit)
    recorded: list[str] = (feature_repo.parent / "stub_args.txt").read_text(encoding="utf-8").split()
    assert recorded == ["verify", "--format", "json", "src/edited.py", "src/new_module.py"]
    assert f"exit={stub_exit}" in output
    assert "slo-python-verifier 0.0.0-stub" in output


def test_gate_run_blocks_when_main_branch_is_missing(feature_repo: Path) -> None:
    """WHEN the routing record names a main branch that does not exist
    THEN the gate prints blocked (changed files unknown) AND never skipped AND never calls the verifier
    """
    _install_stub(bin_dir=feature_repo.parent / "bin")
    (feature_repo / "src/edited.py").write_text("x = 2\n", encoding="utf-8")
    output: str = _run_gate(
        repo=feature_repo, bin_dir=feature_repo.parent / "bin", stub_exit=0, main_branch="no-such-branch"
    )
    assert UNKNOWN_PREFIX + "no merge-base with no-such-branch: " in output
    assert SKIPPED_LINE not in output
    assert not (feature_repo.parent / "stub_args.txt").exists()


def test_gate_run_blocks_on_the_main_branch(feature_repo: Path) -> None:
    """WHEN the gate runs on the main branch itself after a committed .py edit
    THEN it prints blocked (changed files unknown) AND never skipped AND never calls the verifier
    """
    _install_stub(bin_dir=feature_repo.parent / "bin")
    _git(repo=feature_repo, args=["checkout", "-q", "main"])
    (feature_repo / "src/edited.py").write_text("x = 2\n", encoding="utf-8")
    _git(repo=feature_repo, args=["commit", "-q", "-am", "edit on main"])
    output: str = _run_gate(repo=feature_repo, bin_dir=feature_repo.parent / "bin", stub_exit=0)
    assert UNKNOWN_PREFIX + "on main, not a feature branch: " in output
    assert SKIPPED_LINE not in output
    assert not (feature_repo.parent / "stub_args.txt").exists()


def test_gate_run_blocks_when_git_cannot_list_files(feature_repo: Path) -> None:
    """WHEN git finds the merge-base but cannot list files (corrupt index)
    THEN the gate prints blocked (changed files unknown) AND never skipped AND never calls the verifier
    """
    _install_stub(bin_dir=feature_repo.parent / "bin")
    (feature_repo / "src/edited.py").write_text("x = 2\n", encoding="utf-8")
    (feature_repo / ".git/index").write_text("garbage", encoding="utf-8")
    output: str = _run_gate(repo=feature_repo, bin_dir=feature_repo.parent / "bin", stub_exit=0)
    assert UNKNOWN_PREFIX + "git listing failed: " in output
    assert SKIPPED_LINE not in output
    assert not (feature_repo.parent / "stub_args.txt").exists()


def test_gate_block_runs_on_bash_3_2() -> None:
    """WHEN the gate runs under macOS /bin/bash (3.2) THEN it uses no bash-4-only syntax."""
    block: str = _gate_block()
    for bash_four_only in ("mapfile", "readarray", "declare -A", ",,}", "^^}", "&>>", "|&"):
        assert bash_four_only not in block, bash_four_only
    assert "read -r -d ''" in block


def test_gate_run_passes_paths_with_spaces_and_quotes(feature_repo: Path) -> None:
    """WHEN changed .py paths contain spaces, quotes and non-ASCII letters
    THEN the verifier gets each path byte for byte, unquoted and unsplit
    """
    _install_stub(bin_dir=feature_repo.parent / "bin")
    quoted: str = 'src/my dir/it\'s "q".py'
    accented: str = "src/naïve módulo.py"
    (feature_repo / "src/my dir").mkdir()
    (feature_repo / quoted).write_text("z = 1\n", encoding="utf-8")
    _git(repo=feature_repo, args=["add", quoted])
    _git(repo=feature_repo, args=["commit", "-q", "-m", "quoted"])
    (feature_repo / quoted).write_text("z = 2\n", encoding="utf-8")
    (feature_repo / accented).write_text("z = 1\n", encoding="utf-8")
    _run_gate(repo=feature_repo, bin_dir=feature_repo.parent / "bin", stub_exit=0)
    recorded: list[str] = (feature_repo.parent / "stub_args.txt").read_text(encoding="utf-8").splitlines()
    assert recorded == ["verify", "--format", "json", quoted, accented]
