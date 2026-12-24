# Slo Repo Conventions

- Read `README.md` first for any code, architecture, workflow, or testing task in
  this repository. It is the authoritative reference for module layout, the
  runtime chain and the tool bundle. Read `CODING_CONVENTIONS.md` for project-wide
  coding rules and scoped TUI component and adapter conventions. The source-backed
  assessment and remaining review gates are in
  `../../specifications/projects/slo/specifications/101-slo-claude-bridge/refactor/01-refactor.md`.
  KB `slo/operational-reference.md` owns exact operational specifics. The original
  root `RESEARCH.md` is preserved byte-for-byte in the existing KB; see
  `slo/codebase-index.md` → “Local research snapshot — claude-bridge, 2026-11-07”
  for provenance, checksum and historical status. Do not recreate root research
  memory after this verified migration.

## Skills maintenance

Use this checkout's vendored `skills/` tree, not the pipx installation, when
working on its skills. Authored `SKILL.md` files and companion resources are the
source of truth; `skills/INDEX.md` is generated.

From the application root (the directory containing this file), run:

```bash
make refresh-skills
# Equivalent; run either command, not both:
make build-skill-index
```

Both commands recursively scan `skills/**/SKILL.md` and rebuild only
`skills/INDEX.md`. They preserve skill bodies, workflow definitions, samples and
assets, including non-code families such as PDF/presentation. Refresh delegates
to the index builder; it no longer imports upstream prompts or uses
`SLO_CODE_PROMPTS_DIR`. Runtime discovery and user override behavior are unchanged.
See `README.md` for the layered skill structure.

## Workflow-turn counting

Use `skills/orchestration/workflows/SKILL.md#workflow-turns-and-limits`
for counting and stopping rules. One workflow turn is a complete pass through
all required phases, not one agent dispatch. Track partial passes, phase retries
and dispatch limits separately. Disclose a harness budget conflict before launch;
never claim repeated writing attempts were complete writing-and-review cycles.
Limits: eight workflow turns started per task (partial turns included), six
dispatch calls per turn, three retries per failed task, and no retries after an
abort. Resume and takeover preserve task-wide counts. Use `single` at review
gates; process completion alone does not establish workflow acceptance.

## Workflow and testing rules

- **Never run the full test suite with more than 6 workers.** This host is
  shared, and the full suite at `-n auto` (16 workers) uses up the CPU and
  memory for the whole instance. Use
  `poetry run pytest -n 4 -m 'not e2e'`; `-n 6` is the hard ceiling. Do not use
  `make test` or `-n auto`, because `make test` runs `pytest -n auto`. Run
  one full-suite process at a time. Kill your own leftover
  or background pytest processes when the run ends or is abandoned. Apply this
  to every agent and orchestrator brief.

- **Named workflows come from the `workflows/` folder.** When the user names a
  workflow, load `skills/orchestration/workflows/<name>.md` — never a skill
  with a similar-sounding name. `code-test-loop` is Step 1 *inside* the
  Code-Test-Review workflow, not the workflow itself; loading it silently skips
  the language-evals, review and completion-check steps.

- **"Dynamic workflows" runs in the current session by default.** If the user
  says **"dynamic workflows"** (or the common misspelling **"dyanmic
  workflows"**), decompose the named workflow into phases and dispatch them with
  `spawn_sub_agents`, blocking until the synthesis is ready in the same turn.
  Only detach into a headless orchestrator when the request carries an explicit
  detach qualifier — **"headless"**, **"detached"**, **"independent"**, **"in the
  background"**, or **"without blocking"**. A detached orchestrator never calls
  `launch_workflow` itself.

- Outside that shorthand, preserve the normal policy: only use orchestrator /
  `spawn_sub_agents` execution when the user explicitly asks for it.

- **Orchestrator timeouts for slow-test projects.** `spawn_sub_agents` blocks the
  orchestrator's own stream while a child runs, so the parent guard
  `SLO_STREAM_INACTIVITY_TIMEOUT_SECONDS` (default `10800`) — not the child's
  `SLO_SUBAGENT_INACTIVITY_TIMEOUT_SECONDS` (default `7200`) — is the real
  ceiling on a single blocking phase, and a continuously busy child never trips
  its own guard. When a phase's gates run long (e.g. `go test -race ./...`) the
  orchestrator falsely aborts with
  `TimeoutError: main agent stream produced no events ...; treated as hung`.
  Keep parent > child, export both before starting the orchestrator, and prefer
  splitting phases so no single blocking call exceeds the parent guard. See
  KB `slo/headless-workflow-orchestration.md`.

- Do not add any files to document the implementation under the `<project_root>/docs`
  or `<project_root>/implementation` or create any new folders to track your progress.
  Always use the tmp folders and delete the files at the end of the implementation.

- **Verify before you claim.** Follow `skills/engineering/engineering-testing/SKILL.md`
  and `skills/coding/test-verification-policy/SKILL.md` for meaningful behavior,
  boundary and critical failure-path evidence. Run the full non-e2e suite before
  acceptance; baseline exemptions need explicit approval. Report failures and
  blocked checks honestly, never as passing.
