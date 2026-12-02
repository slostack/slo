# 112 Google Connectors Review

Status: READY

## Scope and reviewer independence

Combined review of original specs `112.a.3-gmail-connector.md` and
`112.a.4-google-drive-docs-connector.md` in this checkout only:
`/root/.herdr/worktrees/slo/worktree-slo-mcp/slo`.

Reviewed Python 3.11/Pydantic v2 adapter, OAuth, HTTP, MIME/parser, registry,
foundation lifecycle, CLI/TUI entrypoint journeys, local-aiohttp boundary tests,
and real SQLite evidence. The selected guidance was the checkout skill index;
engineering routing/ownership/testing; coding solution-design, coding-rules,
naming-and-clarity, test-verification-policy and declarative-method-structure;
Python conventions, named arguments/types, declarative structure, client and
docstring rules; the Code-Test-Review workflow and review-feature-code process.

This re-review is independent of the author’s Turn 10 repair and is limited to
nondeferred Gmail/Drive runnable core plus the shared Google/foundation seams.
It reuses unchanged prior review evidence and independently verifies the
catalog repair and its exact regression-sensitivity proof. The final
full-repository gate remains a separate authorized completion step.

## Actual wiring trace

```text
slo connect gmail/google_drive_docs or /connect <id>
  -> ConnectorService.connect()
  -> ConnectorRegistry builtin factory
  -> GmailConnectorAdapter / GoogleDriveDocsConnectorAdapter
  -> GoogleAuthHelper -> ConnectorOAuthFlow + OIDC UserInfo
  -> real connectors.db provider connection/credential/binding publication

Prepared adapter action -> (112.a.2 deferred service permission/confirmation/tool bridge)
  -> adapter.execute() -> local-stubbed Gmail or Drive/Docs HTTP
```

Both lazy builtin factories are present in `src/connectors/registry.py`; Gmail
and Drive connection journeys exercise actual CLI/TUI entrypoints, service,
registry, Google helper, and SQLite. The current shared Google publication path
also preserves the Google-specific cumulative re-consent and actual reduced
scope publication behavior.

## Requirement and evidence map

| Scope | Current evidence | Status |
|---|---|---|
| Gmail A1–A3, A5–A10 runnable adapter/helper core | CLI/TUI OAuth journeys, strict OIDC identity/callback rejection, all six Gmail paths, MIME and bounded REST matrices, frozen single-write plans, cancellation/no-retry and shared teardown tests under `tests/connectors/test_gmail_*.py` | Accepted for adapter/core boundary |
| Gmail A2 shared Google re-consent/reduced grants | `tests/connectors/test_google_consent_publication.py` (ten real OAuth/aiohttp/SQLite cases) | Accepted |
| Drive A1–A6, A8–A10 runnable adapter/client/parser core | CLI/TUI connect, shared lifecycle, stream-boundary, parser, create-plan, revision-guard and recovery tests in `tests/connectors/adapters/google_drive_docs/` | Accepted for adapter/core boundary |
| Drive A2 shared Google re-consent/reduced grants | same ten-case shared publication test | Accepted |
| Registry lazy factories | Gmail production factory test; Drive actual CLI builtin no-adapter test | Accepted |
| Permission, confirmation, tool factory/executor/agent exposure, durable action audit and TOCTOU admission | `112.a.2` does not exist in this checkout (`ConnectorService.execute_action`, permissions, tools and confirmation are absent) | Explicitly deferred by operator; not substituted |

## Fixed finding

### FIX-112-GOOGLE-001 — Drive catalog exposed incompatible scope representations

- **Source:** Drive §6.1 requires `accepted_scope_sets` as OR-of-AND alternatives. Foundation `ConnectorActionSpecDAO` retains both `required_scopes` and `accepted_scope_sets`; a future evaluator could treat a nonempty `required_scopes` as a cumulative AND requirement and incorrectly deny valid `drive.file` / `documents.readonly` alternatives.
- **Path:** `src/connectors/adapters/google_drive_docs/adapter.py`
- **Repair:** The Drive catalog now publishes scope alternatives only through
  `accepted_scope_sets`; `required_scopes=()` avoids an ambiguous parallel
  representation. A focused catalog regression asserts the exact alternatives.
- **Historical repair process:** The reviewer repair itself did not observe a meaningful production RED: its initial focused test passed against the old code. That history is retained and is not rewritten.
- **Bounded later sensitivity evidence:** Turn 10 strengthened the test to assert all five exact action IDs, all five empty `required_scopes`, and all five literal `accepted_scope_sets`. Temporarily restoring the old cumulative `required_scopes` made that exact focused assertion fail; production was then restored byte-identically (`cmp -s` exit 0). This proves the current regression assertion detects the original defect, but does not retroactively change the repair's test-first history.
- **Current reviewer rerun:** `test_drive_action_catalog_declares_required_scope_compatibility` passed in this re-review (1 passed, 2 warnings, exit 0).

## Deferred integration boundaries (user-authorized; not READY blockers)

### DEFER-112-A2-001 — Permission and confirmation execution plane is absent

- **Source:** Gmail A3–A8 and Drive A7–A11; overview Journey 2.
- **Evidence:** `src/connectors/service.py` has no `execute_action`; no
  `src/connectors/permissions/` or `src/connectors/tools/` package exists.
- **Impact:** No Layer 1 scope enforcement, policy precedence, headless refusal,
  confirmation gate, post-approval/re-refresh TOCTOU revalidation, durable
  action audit, ToolExecutor bridge, or `claude-bridge` tool-exclusion can be
  accepted.
- **Disposition:** Explicit user-authorized `112.a.2` deferral. Do not create a
  replacement in Gmail or Drive.
- **Closure:** Implement 112.a.2 as its own foundation slice, then drive the
  real bridge/service journey with the existing adapters.

### DEFER-112-A2-002 — Cross-connector reduced grants are published but not yet action-denied

- **Source:** Gmail A2 and Drive A2.
- **Evidence:** Current tests prove actual returned scope publication and retain
  sibling bindings. The missing permission evaluator means an affected sibling
  action cannot yet fail at Layer 1.
- **Disposition/closure:** Same authorized 112.a.2 deferral; add real
  service/tool calls asserting `ConnectorScopeError` and zero adapter I/O after
  that owner lands.

## Hard-rules pass

- Keyword-only boundaries, explicit annotations, frozen Pydantic DAOs and
  described model fields were inspected in the reviewed adapter paths.
- Adapter ownership remains correct: Google auth owns OAuth/OIDC/refresh/revoke;
  Gmail/Drive clients own vendor HTTP; adapters do not read SQLite; registry
  factories lazily construct zero-argument adapters.
- No Gmail/Drive mutation retry loop was found. Cancellation propagates at the
  adapter/client boundary; recovery IDs are retained at that boundary pending
  112.a.2 durable auditing.
- No Telegram registration or forbidden paths were changed by this pass.

## Re-review acceptance and hard-rules pass

### Nondeferred runnable core: READY

- **Drive §6.1 / foundation DAO:** `GoogleDriveDocsConnectorAdapter.actions()` produces exactly the five specified action IDs. Every action has `required_scopes=()` and represents its authorization as one-scope OR-of-AND alternatives in `accepted_scope_sets`, matching Drive §6.1. This is compatible with foundation `ConnectorActionSpecDAO`, whose two fields remain distinct; Drive no longer supplies a misleading cumulative parallel representation.
- **Shared Google lifecycle:** Reused current successful local OAuth/aiohttp/real-SQLite evidence for cumulative consent, actual reduced/empty grant publication, exact generation rejection, preserved sibling binding and refresh-token omission. The Google-specific foundation reconciliation retains identity, auth-method, generation and CAS guards.
- **Runnable connector boundaries:** Reused successful CLI/TUI connect, real SQLite, local HTTP, parser/stream bounds, frozen create/edit plans, revision conflict, cancellation/no-retry, recovery-handle and owned/borrowed client-lifetime evidence in the two connector handoffs. The catalog test's assertions and current implementation were independently inspected.
- **Hard rules:** Reviewed the changed Drive adapter and strengthened test for explicit types, keyword calls, frozen Pydantic/Field carriers, canonical vocabulary, ownership boundaries, no automatic mutation retries and no new agent/tool wiring. No nondeferred hard-rule violation was found.

### Scope boundary

`112.a.2` remains absent. This READY verdict is **scoped readiness of the runnable adapter/core**, not full-spec integration readiness. The approved absence of permission evaluation, confirmation, tool exposure, agent wiring, TOCTOU admission and durable audit is recorded below as deferred work, not a REVISE reason.

## Verification

All commands ran from `/root/.herdr/worktrees/slo/worktree-slo-mcp/slo` with:

```bash
export SLO_ENV=test SLO_ROOT_DIR="$PWD" SLO_APP_DIR="$PWD" SLO_APP_NAME=slo \
  SLO_LOG_FORMAT=text SLO_DEFAULT_MODEL_NAME=gpt-5.4 SLO_AUTO_VISUALIZE=0 \
  SLO_HERDR_DISABLED=1 SLO_ANTHROPIC_API_KEY=ci-placeholder-tests-are-fully-mocked \
  COLUMNS=120 LINES=40
```

| Command | Result |
|---|---|
| `PYTHONPATH=. poetry run pytest -m 'not e2e' tests/connectors/test_google_consent_publication.py -q --tb=short` | 10 passed, 2 warnings, exit 0 (pre-repair regression run; no RED) |
| `PYTHONPATH=. poetry run pytest -m 'not e2e' tests/connectors/test_gmail_remaining_guards.py -q --tb=short` | 25 passed, 2 warnings, exit 0 (existing behavior; no RED) |
| `PYTHONPATH=. poetry run pytest -m 'not e2e' tests/connectors/adapters/google_drive_docs/test_remaining_contracts.py -q --tb=short` | 39 passed, 2 warnings, exit 0 after catalog repair; focused test was green before repair, so no RED claimed |
| `PYTHONPATH=. poetry run pytest -m 'not e2e' tests/connectors/ -q` | 316 passed, 1 skipped, 1 warning, exit 0 |
| `poetry run black --check src/connectors/adapters/gmail/dao.py src/connectors/adapters/gmail/mime.py src/connectors/adapters/google_drive_docs/adapter.py tests/connectors/adapters/google_drive_docs/test_remaining_contracts.py` | 4 unchanged, exit 0 |
| `poetry run mypy src/connectors/adapters/gmail/dao.py src/connectors/adapters/gmail/mime.py src/connectors/adapters/google_drive_docs/adapter.py tests/connectors/adapters/google_drive_docs/test_remaining_contracts.py` | Success: no issues found in 4 source files, exit 0 |
| `git diff --check` | exit 0 |
| `PYTHONPATH=. poetry run pytest -m 'not e2e' tests/connectors/adapters/google_drive_docs/test_remaining_contracts.py::test_drive_action_catalog_declares_required_scope_compatibility -q --tb=short` | 1 passed, 2 warnings, exit 0 (independent re-review rerun) |

The connector-suite skip is the inherited opt-in TDLib native ABI test, not
Google connector evidence. Per operator instruction, no `make lint`, full pytest,
or other final full-repository verification was run in this review pass.

## Files

This re-review changed only:

- `implementation/112-google-connectors-review.md`

The accepted implementation/test artifacts remain:

- `src/connectors/adapters/google_drive_docs/adapter.py`
- `tests/connectors/adapters/google_drive_docs/test_remaining_contracts.py`

No code or test repair was needed in this re-review. No commit, push, live Google call, new package or external system change was made.
