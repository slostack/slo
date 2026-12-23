---
name: code-test-review
description: Pipeline workflow for turning a specification or task slice into tested code, structured review findings, and a completion assessment.
when_to_use: Use when the user explicitly asks to implement a spec, build a planned task, or take a verified feature slice from specification to tested code.
group: design-and-analysis
kind: workflow
source_prompt: workflows/code-test-review.md
---

# Code-Test-Review

## Skill summary

- **Name:** `code-test-review`
- **Description:** Pipeline workflow for turning a specification or task slice into tested code, structured review findings, and a completion assessment.
- **When to use:** Use when the user explicitly asks to implement a spec, build a planned task, or take a verified feature slice from specification to tested code.
- **Group:** `design-and-analysis`
- **Kind:** `workflow`
- **Source prompt:** `workflows/code-test-review.md`

## Examples

- The user asks: "Implement this feature spec."
- The user asks: "Build this task from the breakdown."
- The user asks: "Take this planned slice from spec to code."

## Guidance

This index entry is a pointer. The full, authoritative workflow lives in one
place to avoid drift:

> **Load and follow `skills/orchestration/workflows/code-test-review.md`.**

That file lists the sub-skills it sequences at the top, then defines the three
pipeline steps (Code + Test Loop → Code Review → Completion Check), evidence-gated progression, and the exit condition. Do not re-derive the
steps from this entry — read the workflow file and execute it.

Sub-skills the workflow sequences (loaded on demand per step):

- Step 1 — `skills/coding/code-test-loop/SKILL.md`
  - How to test — `skills/coding/test-verification-policy/SKILL.md`: journey tests per
    sub-spec, real persistence, mocks only for third-party APIs, end-to-end only as the
    final feature check.
  - Python verifier gate — `skills/orchestration/workflows/code-test-review.md#python-verifier-gate`:
    `slo-python-verifier verify` on changed `.py` files after each edit, re-run by the
    orchestrator before Step 2, findings are Blockers in Step 2; when it is missing,
    Python is blocked and the fix is `slo install slo-python-verifier`.
- Step 2 — `skills/design-and-analysis/review-feature-code/SKILL.md`
- Step 3 — `skills/design-and-analysis/is-the-feature-completed/SKILL.md`
- Always-on — honor conventions from the active `SLO_SKILL_DIR` (or
  `SLO_SKILLS_DIR` compatibility alias); resolve applicable language and layer skills
  there rather than using hard-coded installation paths.
- Overarching guidelines — `coding/solution-design/SKILL.md`,
  `coding/coding-rules/SKILL.md`, `coding/naming-and-clarity/SKILL.md` and
  `coding/test-verification-policy/SKILL.md`, with language-specific skills guiding
  language-specific work.

The authoritative workflow defines the non-negotiables: tell-don’t-ask,
declarative code, test-first development, no regressions, runnable-core scope
without side quests, standard unit/behavioral pytest tests for Python without
elaborate harnesses, the full pytest suite at feature completion, and evidence of
a working system before declaring completion. Use native equivalents for other
languages; read the workflow for the exact gates and blocker handling.
