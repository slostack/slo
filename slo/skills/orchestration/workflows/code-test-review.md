# Workflow: Code-Test-Review

**Type:** Pipeline
**Governs:** All feature implementation work in this repository

Follow [progression and authorization](SKILL.md#progression-and-authorization):
verify phase artifacts, report progress, and ask only for blocking clarification.
External and destructive actions still require explicit operator authorization.

## Scoped guidance and phase handoff contract

**Workflow-turn accounting:** Follow
`skills/orchestration/workflows/SKILL.md#workflow-turns-and-limits`.
Count a full pass through the workflow, not individual phases or agent calls.
Report partial passes and separate harness limits explicitly; never skip review
or treat repeated authoring dispatches as completed workflow turns.
Explicit user instructions override the default workflow-turn and per-turn dispatch
budgets: raise, lower or remove either limit as requested. Record and pass on the
effective limits without resetting consumed counts; runtime caps and other
policies remain separate. See the shared rules above for defaults and scope.


Before Step 1 read `skills/engineering/engineering-routing/SKILL.md` and
`skills/engineering/engineering-testing/SKILL.md`. Record affected languages,
frameworks, test categories, project contracts, selected skill paths/source tiers,
and actual project verification commands. Pass this record to every phase.
Load language/component recipes on demand; do not impose Python syntax or tooling
on Go, TypeScript or an unsupported language. Apply test-first development in every
affected language, using its native tools.

## Additive prerequisite handoff

Resolve the active skills root from `SLO_SKILL_DIR`, or `SLO_SKILLS_DIR` when
only that alias is set. If both differ and the active root is unclear, surface the
conflict. Read its index and honor the applicable conventions; do not hard-code a
home directory or installed package path. Paths below identify skills relative to
that root (omitting the repository's `skills/` prefix).

Use these overarching guidelines in every phase:

- `coding/solution-design/SKILL.md`
- `coding/coding-rules/SKILL.md`
- `coding/naming-and-clarity/SKILL.md`
- `coding/test-verification-policy/SKILL.md`

The routing record preserves this order: project context → overarching guidelines
→ applicable language root → feature/framework recipes → bounded implementation
and verification. Language-specific tasks use the relevant language skills,
including named-argument/type-hint and declarative-structure conventions where
applicable. Specific guidance refines generic defaults; it cannot silently waive
the non-negotiables below. Surface unresolved conflicts as blockers. Pass the
selected paths and their concrete constraints to implementation, review and
completion; this does not change phase order or engineering authority.

### Non-negotiables and scope

- **Tell-don’t-ask:** the domain owner enforces its invariants; callers request
  behavior rather than extracting state to duplicate business rules.
- **Declarative code:** orchestration expresses named intentions; keep core
  decisions cohesive and follow the language's declarative-structure conventions.
- **Test-first development:** write or extend a failing behavior/unit test before
  its production change, then make it pass and refactor with tests green.
- **No regressions:** preserve existing required behavior. Do not delete, disable
  or weaken tests to manufacture a passing result.
- **No side quests:** focus on the runnable core and the specified acceptance
  requirements. Required safety, correctness and integration work remains in scope;
  unrelated refactors, frameworks and speculative enhancements do not. Report
  optional improvements separately rather than implementing them.
- **Simple tests:** use existing fixtures and native test tools. Do not build an
  elaborate test framework, custom runner or multi-service harness for this work.
- **Working system at completion:** passing isolated tests is insufficient. Verify
  the real runnable journey and required regression/build gates on the final code;
  missing evidence or a broken system means blocked/incomplete, not success.

Each phase returns a terminal verdict (READY/COMPLETE, REVISE, or FAILED), concrete
artifact paths, requirement-to-evidence mapping, exact commands/results, deviations
and unresolved blockers. Verify artifacts exist before advancing; a success exit
code without the required evidence is not READY. Revision changes invalidate later
review/completion evidence: return to the responsible implementation/spec phase,
retest and re-review. An execution failure stops progression; a recoverable failed task may be retried
up to three times after the initial attempt, with its cause addressed and within
the current workflow turn's dispatch budget. Never retry an aborted task, even when
the reported cause is a timeout. User cancellation is not permission to restart work.
Do not claim another agent independently reviewed work that was reviewed solo.

For dynamic workflows use in-session spawn_sub_agents unless explicitly detached;
ordinary workflow execution does not itself grant permission to spawn. A detached
orchestrator never launches another detached workflow. A missing optional knowledge
base is non-blocking; follow `skills/design-and-analysis/locate-knowledge-base/SKILL.md`.

## Skills used in this workflow

Load these on demand as each step calls for them — also load the scoped language/component companions selected by the routing record:

| Step | Skill |
|---|---|
| 1 — Code + Test Loop | `skills/coding/code-test-loop/SKILL.md`, `skills/coding/test-verification-policy/SKILL.md` (how to test), [Python verifier gate](#python-verifier-gate) when `.py` files change |
| 2 — Code Review | `skills/design-and-analysis/review-feature-code/SKILL.md` |
| 3 — Completion Check | `skills/design-and-analysis/is-the-feature-completed/SKILL.md` |
| Always-on conventions | `skills/engineering/engineering-ownership/SKILL.md`, `skills/engineering/engineering-testing/SKILL.md`, plus selected language roots |


---

## When to Use

Activate this workflow whenever the operator asks to:

- "Implement this feature spec"
- "Build [feature] based on the spec"
- "Code up [task / ticket / spec]"
- "Implement [task from the breakdown]"
- Complete a task produced by the [Specification Development Workflow](specification-development.md)

The trigger is intent to go from a specification (or a single task extracted from a spec) to running, tested code.

---

## Pre-conditions

Before the first step begins, confirm:

- **A dedicated feature branch is checked out.** Never implement directly on `main`. If the current branch is `main`, create a feature branch first using the naming convention: `<TICKET-ID>-<short-kebab-description>` when a ticket ID is available (e.g. `AGI-42-session-rename`), or `feature-<short-kebab-description>` when there is no ticket (e.g. `feature-refresh-skills-index`). Use `git checkout -b <branch-name>` from an up-to-date `main`.
- A specification document, JIRA task, or clear feature description is available. The agent must have something to implement against — a task without a spec is not ready for this workflow.
- `AGENTS.md` and `docs/RESEARCH.md` have been read (or are already in context).
- The relevant KB folders have been consulted for the feature's surface area.
- Shared policies and only the affected language conventions are loaded through the routing record.
- All applicable `build-*.md` files for the layers this task touches have been read. Do not write a single line of code for a layer whose build rules have not been loaded.

If any pre-condition is not met, satisfy it before entering Step 1.

---

## Acceptance contract

Before Step 1, record the original specification, stable acceptance IDs, required
user journeys, critical risks, verification commands/environment, relevant baseline
failures and unresolved decisions. Map requirements to evidence; additions must cite
their source or a concrete defect. Baseline exclusions and scope deferrals require
explicit approval. Do not silently relax mandatory coding conventions or safety rules.
Use the routing record for authoritative language/component guidance instead of
copying language-specific rules into this workflow. The one exception is the
deterministic verifier gates below, such as the [Python verifier gate](#python-verifier-gate).

## Python verifier gate

The Python verifier (`slo-python-verifier`) checks syntax-level Python rules,
such as KW001 keyword-only signatures, the same way every time. In this workflow
it is a gate, not advice. It applies when the slice changes `.py` files; other
languages have no verifier yet.

Run it through the bash tool from the project root; slo has no verifier agent
tool. Changed files are the `.py` files that differ from where the branch left
`<main-branch>` (from the routing record), plus new untracked ones, minus deletions:

```bash
changed=()
reason=""
list="$(mktemp)"
if [ "$(git rev-parse --abbrev-ref HEAD 2>"$list.err")" = "<main-branch>" ]; then
  reason="on <main-branch>, not a feature branch"
elif ! base="$(git merge-base HEAD <main-branch> 2>"$list.err")"; then
  reason="no merge-base with <main-branch>"
elif ! { git diff -z --name-only --relative --diff-filter=d "$base" -- '*.py' &&
         git ls-files -z --others --exclude-standard -- '*.py'; } >"$list" 2>"$list.err"; then
  reason="git listing failed"
else
  while IFS= read -r -d '' path; do changed+=("$path"); done <"$list"
fi
if [ -n "$reason" ]; then
  err="$(head -n 1 "$list.err" 2>/dev/null)"
  echo "slo-python-verifier: blocked (changed files unknown: $reason: ${err:-no git message})"
elif [ "${#changed[@]}" -eq 0 ]; then
  echo "slo-python-verifier: skipped (no changed .py files)"
elif ! command -v slo-python-verifier >/dev/null 2>&1; then
  echo "slo-python-verifier: blocked (not installed; run: slo install slo-python-verifier)"
else
  slo-python-verifier --version
  status=0
  slo-python-verifier verify --format json "${changed[@]}" || status=$?
  echo "exit=$status"
fi
rm -f "$list" "$list.err"
```

Each run ends in one gate outcome. Write its evidence line exactly:

| Outcome | When | Evidence line |
|---|---|---|
| passed | exit 0 | `slo-python-verifier: 0 finding(s)` |
| findings | exit 1 | `slo-python-verifier: <N> finding(s)` (N from the stderr summary) |
| blocked | not installed | `slo-python-verifier: blocked (not installed; run: slo install slo-python-verifier)` |
| blocked | exit 2 or other | `slo-python-verifier: blocked (exit <code>: <first stderr line>)` |
| blocked | a git command failed, or on `<main-branch>` itself | `slo-python-verifier: blocked (changed files unknown: <reason>: <first git stderr line>)` |
| blocked | orchestrator saw `skipped`, child listed `.py` changes | `slo-python-verifier: blocked (orchestrator saw no changed .py files; child reported changed .py files)` |
| skipped | git succeeded, no changed `.py` files | `slo-python-verifier: skipped (no changed .py files)` |

A missing verifier or exit 2 means Python is blocked, never passed. A failed
git command means the changed files are unknown: blocked, never skipped.
The block needs bash 3.2 or later; do not rewrite it with `mapfile`.

- **Code+Test (Step 1).** After each edit of a `.py` file: Python verifier →
  type checker → tests, then the next increment. The completion signal includes
  the command (it lists every changed .py file), the `--version` line and
  `slo-python-verifier: 0 finding(s)`. With no .py changes, it has a
  `Changed files:` line instead. With findings or blocked, Step 1 is not READY.
- **Orchestrator gate (before Step 2).** The orchestrator does not trust the
  child's line. It runs the gate itself in the child's working directory (the
  dispatch cwd or worktree the Code+Test child edited), never in its own
  checkout. passed → dispatch Review with its own evidence line. skipped is
  accepted only when the child's report lists no changed .py files (no .py path
  in its verify command or `Changed files:` line); otherwise
  record blocked (orchestrator saw no changed .py files). findings → return to
  Step 1; this starts the next workflow turn, as the shared turn rule says.
  blocked → stop and report the cause. A solo run repeats the gate here too.
- **Review (Step 2).** Run the gate (it uses `--format json`) in the same
  working directory as the orchestrator's re-run; skipped there after the
  orchestrator recorded passed or findings is blocked. Every finding is
  a Blocker. Skip a checklist item for a file only when every code in its
  `enforced_by` is proven for that file. A verifier code is proven for a
  changed file only when the gate passed, the code is enabled for the project
  (default set or `enabled` in .slo/verify.toml), and the file is inside that
  code's scope (its default scope, or `[python.scope]`). For any other file the
  reviewer reviews the item. Each code's default scope is listed in the check
  table of the verifier's README (`slo-verifier` repository, `python/README.md`).
  A delegated tool code (`ruff:...`, `pyright-strict`, `pydoclint`,
  `import-linter:...`) is proven only when the project's CI runs that tool with
  that code enabled and configured (ruff codes selected, pydocstyle and pydoclint
  set to Google style with pydoclint `skip-checking-short-docstrings = false`,
  `TID251` `banned-api` entries for `hashlib.md5` and the `unittest.mock`
  patching names in tests, pyright strict), and no option that switches those
  reports off is set (such as ruff's `ignore-fully-untyped`, `mypy-init-return`
  or `allow-star-arg-any`); a nested `tests/` ruff config that uses `extend`
  repeats every `banned-api` entry. "CI runs ruff" alone proves nothing. A mixed item such as
  `[KW001, pyright-strict]` is skipped for a file only when KW001 is proven for
  that file and every listed tool code is proven; otherwise review the part the unproven code
  would cover. Review every other item. Until `enforced_by` marks exist, skip
  only the keyword-only-signature part of the keyword-argument item of
  `code-review-rules` §1.1, and only for files where KW001 is proven; keyword arguments at call sites (including calls
  into third-party code) and its type-hint items still apply. Judge the
  reason on every new `# slo: ignore[...]` line; a vague or false reason is a Blocker.

  Spend that attention on new suppressions. List them with:

  ```bash
  git -c core.quotePath=false diff --relative -U0 "$(git merge-base HEAD <main-branch>)" -- '*.py' |
    awk '/^diff --git /{head=1} head && /^\+\+\+ /{file=substr($0, 5); sub(/^"?b\//, "", file); sub(/"?\t?$/, "", file); head=0; next} /^\+.*# slo: ignore\[/{print file ": " substr($0, 2)}'
  ```

  Each output line is `<path>: <added line>`, so the reviewer sees which file every new suppression is in. `file` is set on **every** `+++ ` header line (the first one after each `diff --git` line, so an added code line that starts with `++` cannot reset it): git still quotes a path that holds `"` or `\` (even with `core.quotePath=false`), so a pattern that matched only `+++ b/` would leave the previous file's name in place. Inside such a quoted path, `"` and `\` stay escaped (`it's \"q\".py`); the file is still the right one. (Each bash tool call is a new shell, so the base is computed again here.) New untracked files have no diff; the reviewer reads their `# slo: ignore` lines directly.

- **CI / pre-commit.** CI installs the verifier without slo, at a release tag
  (repository URL to confirm), and checks the whole project. Exit 1 or 2 blocks
  the merge:

  ```bash
  pipx install "git+https://gitlab.com/slo-stack/slo-verifier.git@vX.Y.Z#subdirectory=python"
  slo-python-verifier verify src tests
  ```

  Pre-commit uses a local hook with `entry: slo-python-verifier verify src tests`,
  `language: system` and `pass_filenames: false`.

## Steps

## Step 1 — Code + Test Loop

**Governing skill:** `skills/coding/code-test-loop/SKILL.md`

Consume the acceptance contract, current routing record and
`skills/coding/coding-rules/SKILL.md`. Work in bounded behavioral increments,
respecting dependency order within a vertical slice rather than completing every
lower layer before wiring its consumers. Use the test-first cadence and the
selected language conventions; keep every increment runnable.

### Testing strategy

How to test is owned by `skills/coding/test-verification-policy/SKILL.md`. Apply it in every sub-spec cycle:

- **Standard pytest for Python.** Write ordinary unit and behavioral pytest tests
  during the loop, using existing fixtures and test clients. No BDD framework,
  custom test DSL, runner or elaborate harness. Behavior tests cover the journey;
  focused unit tests cover critical computation and branches. For other languages,
  use the selected native test tools rather than introducing pytest.
- **Behavior first.** Each acceptance criterion is proven by a journey test: real entry point (controller, CLI, TUI, worker, task, scheduler or event) → application service → domain service → persisted state read back.
- **More behavior tests, fewer method tests.** Add workflow, domain or unit tests only for branches the journey test cannot reach cheaply.
- **Real persistence.** Never mock databases, file stores or internal engines.
- **Mocks only for third-party APIs**, at their client boundary. Use stubs passed in through constructors, factories or parameters for everything else.
- **No end-to-end suite per sub-spec.** End-to-end tests cover only integration-layer scenarios (frontend, full install or run cycle, multi-process or multi-node). They run once, as the final check for the feature.

### Runnable

Make the first milestone the smallest representative user journey: real entry point
→ core behavior → observable terminal result. Verify wiring through the real
application boundary; controlled external substitutes must be declared along with
what they cannot prove. For documentation/skills changes, demonstrate the equivalent
consumer path (discovery/loading → usable guidance → reference-valid artifact).
This is progress, not final acceptance or permission to defer required robustness.
If a genuine prerequisite prevents the slice, identify it and its closure target.

### Early integration feedback

After the runnable milestone, get a bounded, independent **agent review**. This section is its full checklist;
`skills/design-and-analysis/review-feature-code/SKILL.md` governs only the Step 2 final review.

- **What it is:** a read-only review by an agent. The reviewer reads the specification, the code and the tests.
- **What it does not do:** it does not run tests, integration suites or end-to-end checks. Test execution belongs to the implementer in Step 1.
- **What it checks**, for each behavior the specification states:
  - Is it implemented, and wired from the real entry point?
  - Is it covered by a test that follows `skills/coding/test-verification-policy/SKILL.md`?
  - Do the architecture and the remaining plan carry any major risk?
- **What it returns:** a short list of stated behaviors that are missing, unwired or untested, with spec section, file path and closure condition.
- **Status:** advisory, except for concrete blockers. It stays inside Step 1; it is not formal phase progression or a completed workflow turn.
- **Scope:** do not demand final coverage from the first slice.
- **Independence:** use only authorized reviewers or sub-agents. If none is available, report the limitation and request the needed review or authorization. Do not call a self-check independent or silently substitute one.
- Final review in Step 2 remains required.

### Acceptance-ready

Extend the slice to all required journeys and critical failure paths. Apply the
requirement-and-risk map in `skills/engineering/engineering-testing/SKILL.md` and
adequacy gate in `skills/coding/test-verification-policy/SKILL.md`.
Run focused tests per increment, affected suites at milestones, and all agreed
full-suite/static/build/race gates before Step 2. **At feature completion, run the
full pytest suite for every affected Python project**, using its verified project
command and environment (for example, `python -m pytest` from the project root
when that is the repository convention). A focused subset is not the full-suite
gate. Record the command, working directory, environment and result; rerun on the
final code after revisions that invalidate the evidence. Use native full-suite
commands for non-Python projects. Missing dependencies, unavailable environments
or baseline failures must be reported with evidence and disposition, never as a
passing suite. Run end-to-end tests only at
the end of the feature, after the last sub-spec cycle, and only where the policy
calls for them. Baseline exceptions need explicit
approval; unavailable checks are unverified. No disabled tests to manufacture green.

**Output:** implementing files, acceptance-to-evidence map, exact commands/results,
baseline dispositions, deviations, early feedback and remaining blockers. Maintain
a compact current handoff; detailed receipts remain referenced, not recopied.

**READY condition:** all nondeferred acceptance items have appropriate passing
evidence, required gates pass with no regressions, mandatory conventions hold and
no unresolved blockers remain. Explicitly list approved exceptions/deferrals.
When `.py` files changed, the evidence includes `slo-python-verifier: 0 finding(s)`
from the [Python verifier gate](#python-verifier-gate). Before Step 2 the
orchestrator re-runs that gate itself and does not trust this line.

Report the phase result and verify its required artifacts before advancing.

## Step 2 — Code Review

**Governing skill:** `skills/design-and-analysis/review-feature-code/SKILL.md`

Conduct final independent review against the original specification, acceptance
contract, implementation and current evidence. Trace real end-to-end wiring, inspect
assertion quality, applicable conventions, critical risks and baseline dispositions.
Early feedback does not substitute for this review.

Start with the [Python verifier gate](#python-verifier-gate) when `.py` files
changed: run it with `--format json`; every finding is a Blocker. When it is
clean, skip only the checklist items the gate's Review rule allows and judge each new `# slo: ignore[...]`
reason instead.

**Output:** verdict, requirement/evidence map, verification limitations and findings
with stable IDs, source/rule or concrete defect, path/evidence and closure condition.
Optional improvements stay nonblocking; acknowledged debt cannot hide a required
contract or safety failure. Diagrams are useful when they clarify complexity, not
mandatory ceremony for every change.

**READY condition:** required review is complete and no blocking findings remain.
On REVISE return to Step 1 with the finite repair list, retest and re-review affected
work. Reuse unchanged evidence but inspect changed boundaries and any new defects.

Report the phase result and verify its required artifacts before advancing.

## Step 3 — Completion Check

**Governing skill:** `skills/design-and-analysis/is-the-feature-completed/SKILL.md`

Independently verify the agreed checklist against the original specification and
current executable evidence. Do not assume author/reviewer verdicts establish truth.
Check all required deliverables, wired journeys, review closure and required gates.
For Python feature completion, verify full pytest-suite evidence for the final
code, not only focused tests. Confirm a representative real entry-point journey
still runs through the core to an observable result, plus applicable startup,
build and integration checks from the acceptance contract. For documentation-only
work, verify the documented discovery/loading and reference-valid consumer path;
do not claim runtime tests were executed. An unavailable or failing required
check leaves completion blocked/incomplete, with the exact gap reported.
An omitted requirement must cite its source; recommendations cannot invent scope.

**Output:** acceptance status/evidence table, review and gate status, explicit
exceptions/deferrals, and any pending item with its source and closure condition.
Percentages cannot establish readiness. Provide implementation guidance only for
actual gaps; add a dependency graph when it helps resolve multiple pending items.

**READY condition:** every required nondeferred item is verified, final review is
accepted, required gates pass and no unresolved blockers remain. Otherwise return
to Step 1 for implementation gaps and repeat affected verification/review; report
external blockers honestly. Only the operator may approve explicit deferral.

## Exit Condition

- Step 1: acceptance-ready implementation with passing required evidence and gates.
- Step 2: final independent review accepted, with no blocking findings.
- Step 3: original-spec reconciliation confirms no unapproved omissions or unverified
  required items; approved exceptions and deferrals are visible in the final result.
- The final system is working: the real runnable journey and applicable full-suite
  gates (including full pytest for Python feature completion) have current passing
  evidence. Do not declare completion with a broken system or unverified required
  gate; report the blocker instead.



## What Does Not Change

The following rules remain in effect throughout this workflow:

- The test-first code+test cadence and the non-negotiables above apply throughout. Verify each increment green, then proceed. No bulk writes.
- All always-on coding conventions from `CLAUDE.md` apply to every line of code written.
- Secret scanning before commit — eye-scan all staged content for API keys, tokens, bcrypt hashes, and private keys before any `git commit`.
- Confirmation before commit, push, or PR — `ALWAYS SEEK CONFIRMATION BEFORE COMMITTING CODE, PUSHING CODE TO REMOTE REPOSITORIES OR MERGING CODE`.
- The agent still needs to gather context. Reading the relevant `build-*.md` and KB entries is required before writing code for a new layer, not optional.
- When this workflow runs detached, stop it only with `/workflows abort <workflow-id>` (or `SIGTERM` to the orchestrator pid for a shell launch). Never `pkill` / `kill` its process tree, even to snapshot work before a commit. A raw kill leaves a stale handle that makes every later `launch_workflow` in the session fail with `no evidence-backed correction`. See `skills/orchestration/headless-orchestration/SKILL.md` → "Stopping a running workflow".

---

## Quick Reference

```text
Acceptance contract + routing + baseline
Step 1: Runnable slice → early integration feedback → acceptance-ready hardening + gates
        (journey tests per sub-spec; end-to-end only as the final feature check)
        Python: verifier → type checker → tests per edit; "slo-python-verifier: 0 finding(s)"
Gate:   orchestrator re-runs slo-python-verifier on changed files before Step 2
Step 2: Independent final review → bounded repairs through Step 1 when needed
        (verifier findings with --format json are Blockers)
Step 3: Completion check against the original specification and current evidence
```

Use `skills/orchestration/workflows/SKILL.md` for convergence checkpoints, counters,
authorization and stopping rules. A runnable demonstration is not workflow completion.
