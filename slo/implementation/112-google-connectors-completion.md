# 112 Google Connectors Completion Check

Status: FAILED

## Scope and decision

This is the final completion assessment for the operator-approved runnable core of
`112.a.3` (Gmail) and `112.a.4` (Google Drive & Docs), in:

`/root/.herdr/worktrees/slo/worktree-slo-mcp/slo` on branch `worktree/slo-mcp`.

It independently read the original Gmail/Drive specifications, overview and task list,
repository instructions (`SLO.md`, `README.md`, `CODING_CONVENTIONS.md`), current
connector seams, the Gmail and Drive handoffs, and the independent review
`implementation/112-google-connectors-review.md`. It also read the applicable routing,
ownership, testing/review, design/clarity, Python, HTTP-client, and documentation skills.

**Final verdict: FAILED.** The adapter/core evidence and review closure support scoped
offline readiness, but the required final gates did not complete successfully:

1. `make test` exceeded the execution deadline before pytest produced a terminal result;
   its wrapper was terminated before it could record an exit code. The partial log reaches
   98% but contains no pytest summary, so it is not passing evidence.
2. `make lint` completed and exited nonzero with 132 errors in 16 files. Three errors are
   in the current Google test run scope, so the supplied baseline cannot waive the gate.

No implementation or test code was edited during this completion check. No command was
rerun after these final-gate attempts.

## Original acceptance reconciliation

The tables below distinguish the operator-approved runnable adapter/core from original
requirements assigned to the absent `112.a.2` execution plane. It does **not** claim
full-spec agent tool execution.

| Acceptance IDs | Scoped status | Current source / journey evidence | Final-gate consequence |
|---|---|---|---|
| Gmail A1, A2, A3 core read/action normalization, A5/A6 MIME & frozen-plan core, A7 single-attempt uncertain-write core, A8 helper/client lifetime and direct-plan guards, A9 shared lifecycle, A10 MIME/identity validation | Evidence reused, offline | `tests/connectors/test_gmail_cli.py`, `test_gmail_tui.py`, `test_gmail_lifecycle.py`, `test_google_consent_publication.py`, `test_gmail_results.py`, `test_gmail_client.py`, `test_gmail_failure_bounds.py`, `test_gmail_mime*.py`, `test_gmail_remaining_guards.py`, `test_gmail_read_previews.py` | Not accepted: final test gate has no terminal result and lint has new run-scope errors. |
| Drive A1–A6 core, A7 read/parser core, A8 frozen-plan core, A9 recovery-handle core, A10 revision/tab-safe edit core, A11 catalog/lifetime core | Evidence reused, offline | `tests/connectors/adapters/google_drive_docs/test_connect_journey.py`, `test_document_parser.py`, `test_drive_docs_journey.py`, `test_remaining_contracts.py`, `test_stream_boundary.py`; exact catalog compatibility regression was independently reviewed | Not accepted: same final-gate blockers. |
| Gmail A3–A8 and Drive A1/A3/A4/A7–A11 portions requiring policy commands, `ConnectorToolFactory`, `ToolExecutor`, agent binding, Layer 1 checks, confirmation modal/headless behavior, revalidation, durable audit and ToolMessage/bridge proof | Deferred with explicit authority | `112.a.2` is absent: no `ConnectorService.execute_action`, `src/connectors/permissions/`, or `src/connectors/tools/`; review report records this exact boundary | `DEFER-112-A2-001`: approved, not an independently accepted implementation. |
| Gmail A2 / Drive A2 denial of actions after a sibling loses scopes | Deferred with explicit authority | Google helper/service tests prove truthful reduced/empty returned grant publication and sibling binding retention, but no Layer 1 evaluator exists | `DEFER-112-A2-002`: approved; no action-denial claim. |

### Wiring and critical-risk inspection

- `src/connectors/registry.py` has lazy zero-argument factories for both `gmail` and
  `google_drive_docs`; no Telegram factory is registered.
- `src/cli/app.py` mounts `connector_app` and exposes `slo connect`; the Gmail and Drive
  handoffs record actual no-`--adapter` Typer journeys through the registry, shared auth
  helper, local aiohttp Google stubs, and real disposable SQLite.
- `SlashRouter._handle_connect` opens the connector modal with the supplied connector ID;
  `ConnectorConnectScreen` delegates connection lifecycle to `ConnectorService`. The
  corresponding handoff evidence records real `/connect gmail` and
  `/connect google_drive_docs` manual-paste journeys, including constrained TUI sizes.
- `GoogleAuthHelper` owns PKCE/OIDC UserInfo/refresh/revoke. Gmail and Drive adapters
  delegate to it and do not read SQLite. Their HTTP clients use local aiohttp stubs in
  existing evidence; the adapters preserve single-attempt mutation behavior and owned vs.
  borrowed client closure rules.
- The review report is READY for this nondeferred adapter/core scope and closed
  `FIX-112-GOOGLE-001`: Drive publishes `required_scopes=()` plus exact
  `accepted_scope_sets` alternatives. Its regression-sensitivity proof is recorded in the
  Drive handoff. This review closure is valid evidence but cannot replace the failed final
  gates.

## Final verification record

Both commands were launched **once**, separately, from the required worktree. No readable
`environments/tests.env` exists, so `make test` used Makefile's clean-checkout fallback;
the supplied exports were also explicitly set before both commands.

```bash
export SLO_ENV=test SLO_ROOT_DIR="$PWD" SLO_APP_DIR="$PWD" SLO_APP_NAME=slo \
  SLO_LOG_FORMAT=text SLO_DEFAULT_MODEL_NAME=gpt-5.4 SLO_AUTO_VISUALIZE=0 \
  SLO_HERDR_DISABLED=1 SLO_ANTHROPIC_API_KEY=ci-placeholder-tests-are-fully-mocked \
  COLUMNS=120 LINES=40
```

| Command | Cwd | Result | Log / exit receipt |
|---|---|---|---|
| `make test` | `/root/.herdr/worktrees/slo/worktree-slo-mcp/slo` | **FAILED execution / no terminal pytest result.** Tool deadline exceeded at 1800 seconds. Captured output reaches 98% but ends before pytest's pass/fail/skip summary. The shell wrapper was terminated before it could write the intended exit receipt. | `/tmp/112-google-connectors-make-test-20261128.log`; intended `/tmp/112-google-connectors-make-test-20261128.exit` is absent. |
| `make lint` | same | **exit 2** (`make` propagating mypy exit 1): `Found 132 errors in 16 files (checked 1173 source files)`. | `/tmp/112-google-connectors-make-lint-20261128.log`; `/tmp/112-google-connectors-make-lint-20261128.exit` contains `2`. |

The `make test` log identifies the correct root directory and command environment, but a
partial progress display is not executable acceptance evidence. It must be treated as a
blocked final test gate, not as 98% passed. Per instruction, it was not rerun.

### Lint baseline and new errors

The operator supplied a baseline of **129 errors in 15 untouched files**. This run reports
**132 errors in 16 files**. The full gate is nonzero and therefore does **not** pass.

New errors in the run's Google-associated file set are exactly three, all in:

```text
tests/connectors/adapters/test_google_auth.py:256 [func-returns-value]
tests/connectors/adapters/test_google_auth.py:258 [func-returns-value]
tests/connectors/adapters/test_google_auth.py:264 [func-returns-value]
```

The error messages state that the relevant test helper calls return no value where mypy
expects one. These are introduced/run-scope typing blockers; no repair was made because
repairs would invalidate the final-code evidence. The remaining 129 errors are consistent
in count with the supplied baseline and appear in the previously named TUI/test files,
including `src/tui/headless_workflow_visualizer.py`,
`src/tui/widgets/sub_agent_fleet_row.py`, and
`tests/tui/test_transcript_projector.py`.

## Existing focused evidence and RED history

No new production RED/GREEN loop was run in this completion step. Historical evidence
is retained rather than fabricated:

- Gmail's handoff records genuine RED/green evidence for exact preview labels and for the
  Google cumulative-consent publication repair, then connector suite results including
  `316 passed, 1 skipped` at the latest shared checkpoint.
- Drive's handoff records genuine stream-boundary RED/green evidence and an exact
  `required_scopes` regression-sensitivity RED for `FIX-112-GOOGLE-001`, followed by the
  same `316 passed, 1 skipped` connector-suite checkpoint.
- The skipped test is the opt-in Telegram native ABI test; it is not Google evidence and
  it was not rerun in this final completion step.

## Approved deferrals and external limitations

- `112.a.2` remains absent by user approval: permissions/policy, confirmation modal,
  ToolFactory/ToolExecutor/agent exposure, headless refusal, Stage A/Stage B TOCTOU
  revalidation, durable audit/reconciliation and bridge exclusion proof. These are
  deferred, not silently accepted.
- Live Google OAuth/API compatibility, Cloud project/API setup, account sign-in, actual
  email delivery, Drive ACL/Workspace policy behavior and public OAuth verification are
  unverified. Offline proof uses local aiohttp Google endpoints plus real SQLite/filesystem.
- The later Telegram public connector name remains **`telegram`**, not `telegram_tdlib`.
  Telegram was neither registered nor edited by this scope.

## Completion conditions

To change this verdict, the owning implementation phase must first correct the three
Google test typing errors, then obtain an authorized fresh final verification cycle that
finishes `make test` with a terminal result and runs a clean/non-regressed `make lint`.
The user explicitly instructed no repair or rerun in this completion step.

## Files changed by this completion step

- `implementation/112-google-connectors-completion.md` (this report only)

No commit or push was performed.
