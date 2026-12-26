---
name: gitlab-code-test-review
description: Complete the Code-Test-Review implementation cycle while managing the GitLab issue lifecycle — pick an assigned issue, implement it with tests, open an MR, and close the issue on merge.
when_to_use: Use when the user asks to implement a GitLab issue, pick up a ticket from the backlog, or complete a coding task that is tracked as a GitLab issue moving through Todo → In-Progress → Code-Review → Closed.
group: orchestration
kind: workflow
---

# Workflow: GitLab Code-Test-Review

**Type:** Pipeline
**Governs:** All feature implementation work tracked as a GitLab issue in this repository
**Extends:** [Code-Test-Review](code-test-review.md) + [GitLab Issues](../../git-ops/gitlab-issues/SKILL.md)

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
on Go, TypeScript or an unsupported language. For Go use the test-first cadence.

## Additive prerequisite handoff

The coding phase also consumes `skills/coding/coding-rules/SKILL.md` before
implementation. The routing record preserves this order: project context →
generic coding rules → applicable language root → applicable feature/framework
recipes → bounded implementation and verification. Applicable specific guidance
overrides the generic default on the affected point; unresolved
specific-to-specific conflicts remain explicit blockers. This is a read and
handoff requirement only; it does not change phase order, review meaning,
completion meaning, GitLab lifecycle, or engineering authority.

Each phase returns a terminal verdict (READY/COMPLETE, REVISE, or FAILED), concrete
artifact paths, requirement-to-evidence mapping, exact commands/results, deviations
and unresolved blockers. Verify artifacts exist before advancing; a success exit
code without the required evidence is not READY. Revision changes invalidate later
review/completion evidence: return to the responsible implementation/spec phase,
retest and re-review.
An execution failure stops progression; a recoverable failed task may be retried
up to three times after the initial attempt, with its cause addressed and within
the current workflow turn's dispatch budget. Never retry an aborted task, even when
the reported cause is a timeout. User cancellation is not permission to restart work.
Do not claim another agent independently reviewed work that was reviewed solo.

For dynamic workflows use in-session spawn_sub_agents unless explicitly detached;
ordinary workflow execution does not itself grant permission to spawn. A detached
orchestrator never launches another detached workflow. A missing optional knowledge
base is non-blocking; follow `skills/design-and-analysis/locate-knowledge-base/SKILL.md`.

## Skills used in this workflow

| Step | Skill |
|---|---|
| Pre-step — Issue pickup | `skills/git-ops/gitlab-issues/SKILL.md` |
| 1 — Code + Test Loop | `skills/coding/code-test-loop/SKILL.md` |
| 2 — Language Evals | [language-evals](../language-evals/SKILL.md) |
| 3 — Code Review | `skills/design-and-analysis/review-feature-code/SKILL.md` |
| 4 — Completion Check | `skills/design-and-analysis/is-the-feature-completed/SKILL.md` |
| 5 — Create MR | `skills/git-ops/ship-feature/SKILL.md` (through MR creation), `skills/git-ops/gitlab-issues/SKILL.md` |
| 6 — Merge + close | `skills/git-ops/ship-feature/SKILL.md` (merge step), `skills/git-ops/gitlab-issues/SKILL.md` |
| Commit conventions | `skills/git-ops/branching-and-commit-conventions/SKILL.md` |

---

## When to Use

Activate this workflow whenever the operator asks to:

- "Pick up a GitLab issue and implement it"
- "Work from the backlog"
- "Implement issue #N"
- "Take the next assigned ticket"
- "Complete [task] and move it through the board"

This is the Code-Test-Review workflow with GitLab issue lifecycle management wrapped around it. Every step from Code-Test-Review remains in full force. The additions are: issue pickup before coding starts, label transitions at each gate, MR creation after completion, and issue closure on merge.

---

## GitLab Issue Workflow States

Issues move through these states in order. Never skip states unless the user explicitly instructs it.

| Label | Meaning | Transition trigger |
|---|---|---|
| `Todo` | Assigned but not started | default for new issues |
| `In-Progress` | Active implementation | pre-step: issue pickup |
| `Code-Review` | MR open, awaiting review | after MR is created |
| `Testing` | Under QA or acceptance test | optional, if user requests |
| `Released` | Deployed to an environment | explicit user request only |
| `Closed` | Done — GitLab issue state | merge completes |

Rules:
- Exactly one open-workflow label from `Todo`, `In-Progress`, `Code-Review`, `Testing` is active at any time.
- `Released` is a deployment marker, not a flow label — it may be added after closure.
- `Closed` is a GitLab state, not a label. Use `stateEvent:CLOSE` via GraphQL to close.

---

## Pre-conditions

Before the pre-step begins, confirm:

- `glab` is installed and authenticated (`glab version && glab auth status`).
- A dedicated feature branch is checked out. Never implement directly on `main`.
  - Branch naming: `<ISSUE-ID>-<short-kebab-description>` when an issue ID is available (e.g. `19-orders-backend-scaffold`), or `feature-<short-kebab-description>` when there is no issue.
- `AGENTS.md` and `docs/RESEARCH.md` have been read (or are already in context).
- The relevant KB folders have been consulted for the feature's surface area.
- All applicable `build-*.md` files for the layers this task touches have been read.
- Shared engineering policies and scoped language/component rules are loaded through engineering-routing.

---

## Pre-Step — Issue Pickup

**GitLab skills used:** `gitlab-issues`

**What this step does:**

Identify the issue to work on, confirm it is assigned to you, and advance its label from `Todo` to `In-Progress`.

1. List your assigned issues in `Todo` state:

   ```bash
   source ~/.zshrc && glab issue list --repo <group/project> --assignee @me --label Todo
   ```

2. If the user named a specific issue (e.g. "implement issue #42"), resolve it directly:

   ```bash
   source ~/.zshrc && glab issue view 42 --repo <group/project>
   ```

3. If multiple `Todo` issues are assigned and none was named, present the list and ask the user which one to pick.

4. Confirm the issue exists, is open, and is in `Todo` state. If it is already `In-Progress`, confirm it is the same one the user wants to continue. If it is in `Code-Review` or later, ask before overriding.

5. Move the issue from `Todo` to `In-Progress`:

   ```bash
   source ~/.zshrc && glab issue update <iid> --repo <group/project> --unlabel Todo --label In-Progress
   ```

6. Verify the transition:

   ```bash
   source ~/.zshrc && glab issue view <iid> --repo <group/project>
   ```

**Output produced:**

- Issue IID and URL noted in conversation
- Issue title confirmed as the implementation target
- Issue is now labeled `In-Progress`

**Context carried forward:**
- Issue IID (used in Steps 5 and 6)
- Issue title and description (drives the implementation)
- Feature branch name

---

Report the phase result and verify its required artifacts before advancing.

---

## Step 1 — Code + Test Loop

**Governing skill:** `skills/coding/code-test-loop/SKILL.md`

This step is identical to Step 1 of the [Code-Test-Review workflow](code-test-review.md). All rules apply without exception.

The Step 1 handoff also includes `skills/coding/coding-rules/SKILL.md` and the
routing record from the workflow preconditions; it does not alter the GitLab
issue or MR lifecycle.

Follow the canonical workflow's Acceptance contract and Step 1 milestones:
Runnable slice → early integration feedback → Acceptance-ready hardening and gates.
Use its baseline approval, test cadence and evidence rules without duplicating them.
Apply its Testing strategy: journey tests per sub-spec, real persistence, mocks only
for third-party APIs, end-to-end only as the final feature check
(`skills/coding/test-verification-policy/SKILL.md`).
Keep all applicable coding conventions and GitLab issue lifecycle requirements.

**READY condition:** the canonical Step 1 evidence gate is met, including all required
nondeferred acceptance items, no introduced regressions and explicit baseline dispositions.



---

Report the phase result and verify its required artifacts before advancing.

---

## Step 2 — Language Evals

**Governing skill:** [language-evals](../language-evals/SKILL.md)

This step is identical to Step 2 of the [Code-Test-Review workflow](code-test-review.md). All rules apply without exception.

**READY condition:** the skill's overall result is to continue. Ordinary findings
return to Step 1; a blocked result stops the workflow. Database findings wait for the
user's decision, as the skill describes. With no user to ask, the workflow stops here
as `awaiting the user's decision`. That is not READY, and Step 3 does not start.

---

Report the phase result and verify its required artifacts before advancing.

---

## Step 3 — Code Review

**Governing skill:** `skills/design-and-analysis/review-feature-code/SKILL.md`

This step is identical to Step 3 of the [Code-Test-Review workflow](code-test-review.md). All rules apply without exception.

Conduct a structured review of the Step 1 implementation against the issue description and any linked specification:

1. Read the Step 2 result. For Python changes, follow
   [Language Evals and the review](../../languages/python/code-review-rules/SKILL.md#language-evals-and-the-review).
2. Extract all requirements as a checklist from the issue / spec.
3. Inventory every implementation file by layer.
4. Map each requirement to its implementation (Covered / Partial / Not Covered).
5. Trace the end-to-end flow — no dead code, no disconnected workers, no unregistered queues.
6. Analyze test coverage — untested files, missing decision branches, missing error paths.
7. Check compliance against all applicable coding conventions.
8. Compile findings: Glaring Gaps (must fix), Nice-to-Haves, Temporary Shortcuts.

If Glaring Gaps are found, return to Step 1 before the review is complete.

**READY condition:** review report is complete; no Glaring Gaps remain.

---

Report the phase result and verify its required artifacts before advancing.

---

## Step 4 — Completion Check

**Governing skill:** `skills/design-and-analysis/is-the-feature-completed/SKILL.md`

This step is identical to Step 4 of the [Code-Test-Review workflow](code-test-review.md). All rules apply without exception.

Reconcile the accepted checklist against the original issue/specification and current
implementation and executable evidence using canonical Step 4. Identify missing items
by source and closure condition; do not use a completion percentage as a readiness gate.

**READY condition:** every required nondeferred item is verified, independent review
is accepted, required gates pass and no unresolved blockers remain. Otherwise return
to Step 1 for repairs; scope deferral requires explicit operator approval.



---

Report the phase result and verify its required artifacts before advancing.

---

## Step 5 — Create MR and Advance to Code-Review

**GitLab skills used:** `ship-feature` (Steps 1–8 only — up to and including MR creation; not merge), `gitlab-issues`

**What this step does:**

Open the MR for the completed feature branch and move the GitLab issue from `In-Progress` to `Code-Review`.

### 5a — Detect platform and verify auth

```bash
git remote get-url origin
source ~/.zshrc && glab version && glab auth status
```

### 5b — Stage and commit

Stage only the files relevant to the feature. Never use `git add -A` blindly.

```bash
git add <file1> <file2> <directory/>
git diff --cached --stat
```

Eye-scan staged content for secrets (API keys, tokens, private keys, bcrypt hashes) before committing.

Compose the commit message following `branching-and-commit-conventions`:

```
<ISSUE-ID> <one-line imperative summary>

- What changed and why (grouped by concern)
- Files modified or created

Co-Authored-By: Claude <noreply@anthropic.com>
```

Always show the proposed commit message before running `git commit`. Seek confirmation.

```bash
git commit -m "$(cat <<'EOF'
<title>

<body>

<footer>
EOF
)"
```

### 5c — Push branch

```bash
git push -u origin HEAD
```

### 5d — Open MR

```bash
source ~/.zshrc && glab mr create \
  --title "<issue-id> <title from commit message>" \
  --description "<multi-line description: what was implemented, which files, test coverage, link to issue>" \
  --target-branch main \
  --source-branch <current-branch> \
  --no-editor
```

Capture the MR URL.

### 5e — Advance issue label

Move the issue from `In-Progress` to `Code-Review`:

```bash
source ~/.zshrc && glab issue update <iid> --repo <group/project> --unlabel In-Progress --label Code-Review
```

Verify:

```bash
source ~/.zshrc && glab issue view <iid> --repo <group/project>
```

**Output produced:**

- MR URL
- Issue is now labeled `Code-Review`

---

**[PAUSE — MANDATORY before Step 6]**

Explicit operator authorization to merge is required.

Present:

> "Step 5 complete.
>
> MR: <URL>
> Issue #N is now `Code-Review`.
>
> Awaiting review and your instruction to merge. When you are ready, say 'merge' or 'ship it'."

Do **not** proceed to Step 6 without an explicit merge instruction from the operator.

---

## Step 6 — Merge MR and Close Issue

**Triggered by:** explicit operator instruction to merge ("merge", "ship it", "land it", "merge the MR")

**GitLab skills used:** `ship-feature` (Step 9–10), `gitlab-issues`

**What this step does:**

Merge the MR, return to main, and close the GitLab issue.

### 6a — Merge MR

```bash
source ~/.zshrc && glab mr merge --yes <MR_NUMBER>
```

If the merge fails due to a pending pipeline or conflicts:

```bash
source ~/.zshrc && glab mr merge <MR_NUMBER> --squash=false --remove-source-branch=false --yes
```

If there are merge conflicts, stop immediately, report the conflict, and ask the user how to proceed. Do not force-merge.

### 6b — Return to main and pull

```bash
git checkout main
git pull origin main
git log --oneline -3
```

Confirm the latest commit is the merge commit.

### 6c — Close the issue

Use the GraphQL mutation to transition the issue to `Closed` state:

```bash
source ~/.zshrc && glab api graphql -f query='mutation {
  workItemUpdate(input:{
    id:"gid://gitlab/WorkItem/<GLOBAL_ID>",
    stateEvent:CLOSE
  }) {
    workItem { iid state webUrl }
    errors
  }
}'
```

To get the global ID if not already known:

```bash
source ~/.zshrc && glab api graphql -f query='{ project(fullPath: "<group/project>") { workItem(iid: "<iid>") { id iid state } } }'
```

### 6d — Released label (conditional)

Apply only when the user explicitly asks ("mark it as released", "move to Released", "it's deployed"):

```bash
source ~/.zshrc && glab issue update <iid> --repo <group/project> --label Released
```

`Released` does not reopen the issue — it is a deployment marker added after closure.

**Output produced:**

- Merge commit hash on `main`
- Issue is `Closed` (GitLab state)
- Issue carries `Released` label if user requested it

---

## Exit Condition

The GitLab Code-Test-Review Workflow is complete when:

- **Pre-Step:** Issue is `In-Progress`, feature branch is checked out.
- **Step 1:** Acceptance-ready behaviors verified; all required gates pass with explicit baseline dispositions.
- **Step 2:** Language Evals result is to continue, with no database finding awaiting a decision.
- **Step 3:** Code review report complete, no Glaring Gaps remain.
- **Step 4:** All required nondeferred items verified; independent review accepted and required gates pass.
- **Step 5:** MR is open, issue is `Code-Review`.
- **Step 6:** MR is merged, `main` is updated, issue is `Closed` (and `Released` if requested).

---

## What Does Not Change

The following rules remain in effect throughout this entire workflow:

- The code+test cadence is non-negotiable. Follow the selected language test ordering, verify each unit green, then proceed.
- All always-on coding conventions from `CLAUDE.md` apply to every line of code written.
- Secret scanning before every commit — eye-scan all staged content for API keys, tokens, bcrypt hashes, and private keys.
- **Confirmation before commit, push, or PR** — never commit, push, or create an MR without showing the operator the commit message and awaiting explicit approval.
- **Step 6 is always gated** — never merge or close an issue without an explicit operator instruction.
- `glab` commands require `source ~/.zshrc &&` prefix because `GITLAB_TOKEN` is set there.
- Never use `git add -A` or `git add .` blindly — always stage by explicit path and verify with `git diff --cached --stat`.

---

## Quick Reference

```
Trigger: "implement issue #N" / "pick up the next ticket" / "work on [issue]"

Pre-conditions: glab auth OK, feature branch checked out,
                AGENTS.md and docs/RESEARCH.md loaded, build-*.md for task layers loaded

Pre-Step: Find assigned Todo issue → move to In-Progress

Step 1: Code + Test Loop (write unit → type checker → test → green → repeat)
        └─ Output: acceptance-ready implementation and required gates passed

Step 2: Language Evals (language-evals skill)
        └─ Output: result lines; return to Step 1 on ordinary findings, wait for the user on database findings

Step 3: Code Review (completeness, flow, test coverage, conventions)
        └─ Output: review report; return to Step 1 if Glaring Gaps

Step 4: Completion Check (original-spec reconciliation and current evidence)
        └─ Output: completion assessment; return to Step 1 if incomplete

Step 5: Create MR + move issue to Code-Review
        └─ Output: MR URL, issue is Code-Review
        └─ [MANDATORY GATE — await merge instruction]

Step 6: Merge MR + Close issue (triggered by operator)
        └─ Output: main updated, issue Closed (+ Released if requested)

Label transitions:
  Todo → In-Progress  (pre-step)
  In-Progress → Code-Review  (step 5)
  Code-Review → Closed  (step 6)
  Closed + Released  (step 6, if user requests)
```
