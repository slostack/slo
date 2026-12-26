---
name: language-evals
description: Run each changed language's slo-<language>-verifier after the code is runnable; skip the evals for a language whose verifier is not present.
when_to_use: Use as the Language Evals step of an implementation workflow, after Code + Test is READY and before Code Review.
group: orchestration
kind: skill
---

# Language Evals

## Skill summary

- **Name:** `language-evals`
- **Description:** Run each changed language's verifier after the code is runnable.
- **When to use:** After Code + Test is READY and before Code Review.
- **Group:** `orchestration`
- **Kind:** `skill`

## Examples

- Code + Test is READY with changed Python files: run the block, then act on its last line.
- The verifier is not present: copy the `not present, evals skipped` line and go on.

## Guidance

The orchestrator runs this step (in a solo run, the single agent does). It runs
after Code + Test is READY. A verifier checks syntax-level rules the same way
every time.

### Run it

Run the block below with the bash tool; slo has no verifier agent tool. Run it in
the working directory the Code + Test agent edited (the dispatch cwd or
worktree), never your own checkout. Replace `<main-branch>` with the main branch
from the routing record.

It lists the files that differ from where the branch left `<main-branch>`, plus
new untracked ones, minus deletions. Then, for each language among them, it first
checks that the verifier is present, and only then runs it.

| Language | Files | Executable |
|---|---|---|
| Python | `.py` | `slo-python-verifier` |
| Go | `.go` | `slo-golang-verifier` |
| TypeScript | `.ts .tsx .mts .cts` | `slo-typescript-verifier` |
| JavaScript | `.js .jsx .mjs .cjs` | `slo-javascript-verifier` |
| Database schema | `.sql .prisma` | Every verifier named by a `verifier = "<language>"` line in a `[[database.source]]` of `.slo/verify.toml` |

Only `slo-python-verifier` exists today.

Without a `[[database.source]]`, `.sql` and `.prisma` files are left out. The block
does not match paths: each verifier ignores the `.sql` and `.prisma` files that its
own sources do not list.

```bash
reason=""
list="$(mktemp)"
if [ "$(git rev-parse --abbrev-ref HEAD 2>"$list.err")" = "<main-branch>" ]; then
  reason="on <main-branch>, not a feature branch"
elif ! base="$(git merge-base HEAD <main-branch> 2>"$list.err")"; then
  reason="no merge-base with <main-branch>"
elif ! { git diff -z --name-only --relative --diff-filter=d "$base" &&
         git ls-files -z --others --exclude-standard; } >"$list" 2>"$list.err"; then
  reason="git listing failed"
fi
if [ -n "$reason" ]; then
  err="$(head -n 1 "$list.err" 2>/dev/null)"
  echo "Language evals: blocked (changed files unknown: $reason: ${err:-no git message})"
else
  evaluated=0
  findings=0
  blocked=0
  for language in python golang typescript javascript; do
    has_source=no
    if grep -Eqs '^[[:space:]]*\[\[[[:space:]]*database\.source' .slo/verify.toml &&
       grep -Eqs "^[[:space:]]*verifier[[:space:]]*=[[:space:]]*[\"']$language[\"']" .slo/verify.toml; then
      has_source=yes
    fi
    files=()
    while IFS= read -r -d '' path; do
      case "$language:$path" in
        python:*.py | golang:*.go) files+=("$path") ;;
        typescript:*.ts | typescript:*.tsx | typescript:*.mts | typescript:*.cts) files+=("$path") ;;
        javascript:*.js | javascript:*.jsx | javascript:*.mjs | javascript:*.cjs) files+=("$path") ;;
      esac
      case "$has_source:$path" in
        yes:*.sql | yes:*.prisma) files+=("$path") ;;
      esac
    done <"$list"
    [ "${#files[@]}" -eq 0 ] && continue
    evaluated=1
    verifier="slo-$language-verifier"
    if ! command -v "$verifier" >/dev/null 2>&1; then
      echo "$verifier not present, evals skipped"
      continue
    fi
    "$verifier" --version
    status=0
    "$verifier" verify --format json "${files[@]}" 2>"$list.err" || status=$?
    cat "$list.err" >&2
    case "$status" in
      0) echo "$verifier: passed (exit 0)" ;;
      1) findings=1; echo "$verifier: findings (exit 1), listed above" ;;
      *) blocked=1; echo "$verifier: blocked (exit $status: $(head -n 1 "$list.err"))" ;;
    esac
  done
  if [ "$evaluated" -eq 0 ]; then
    echo "Language evals: nothing to evaluate (no changed files in a supported language), continue to the next step"
  elif [ "$blocked" -eq 1 ]; then
    echo "Language evals: blocked, stop and report"
  elif [ "$findings" -eq 1 ]; then
    echo "Language evals: findings, return to Step 1"
  else
    echo "Language evals: continue to the next step"
  fi
fi
rm -f "$list" "$list.err"
```

The block needs bash 3.2 or later; do not rewrite it with `mapfile`.

### Act on the result

Copy the result lines as printed; do not compose your own. Carry them to Code
Review and into the final summary.

| Result | What to do |
|---|---|
| `passed` | Continue. |
| `not present, evals skipped` | Continue with the next language, then the next workflow step. |
| `findings` | Sort the printed JSON by `code`. Ordinary findings return to Step 1 to be fixed. This starts the next workflow turn; then run this step again. Database findings follow [Database findings](#database-findings). |
| `blocked` | Stop and report the reason. |
| `nothing to evaluate` | Continue. |

The last line is the overall result: any blocked language stops the workflow;
otherwise ordinary findings return to Step 1 and database findings wait for the
user; otherwise continue. When one language is blocked and another has findings,
stop and report both; do not return to Step 1 yet.

A verifier that is not present, for example
`slo-python-verifier not present, evals skipped` or
`slo-golang-verifier not present, evals skipped`, is not a failure, a blocker, a
retry or a question to the user. Do not install it. Never report it as passed.

One safeguard: if Step 1 reported added or edited files in a supported language
but the block says there is nothing to evaluate, it ran in the wrong folder:
blocked, not skipped. Run it again in the right one.

### Database findings

A database finding has a code that starts with `DB`, `CH` or `QRY`. An `LNT000`
whose message names one of these codes belongs to the same finding. The choice is
the user's, because it is about their data and product.

1. Show the path, line, code and message as printed.
2. Ask: fix the design, or accept it with your reason?
3. Do exactly what the user chose, then run this step again:
   - **Fix:** Step 1 makes the change the user described. This starts the next turn.
   - **Accept:** add one comment on the reported line, with that code and the user's
     own words. Use `--` in SQL, `#` in Python code, and `//` in Go, TypeScript,
     Vue and Prisma code. Without a reason, ask for one.
4. If the finding is still there, show it and ask again. Do not try another fix.

With no user to ask, or no answer, change nothing. Report each database finding as
`awaiting the user's decision` and stop the workflow. This is not a pass and not a
completed run.

When both kinds are present, ask about the database findings first, then send the
ordinary findings and any chosen fix to Step 1. With no user, send only the ordinary
findings. When only database findings are left, do not return to Step 1, whatever the
last line says.

Never choose a new key, index, table or query shape on your own. Never write a reason
yourself. Never run `--write-baseline` or edit a baseline file: when a rule has not
been adopted yet, give the user the command to run.

Before you set `partition_key = true` under `[database]`, ask the user whether this
project splits its data by a partition key, and wait for a clear yes. With no user,
leave it off and say so in the final summary.

Carry this list to Code Review and into the final summary:

    Database decisions
    - <path>:<line> <CODE> awaiting the user's decision
    - <path>:<line> <CODE> fixed: <what the user chose>
    - <path>:<line> <CODE> accepted: "<the user's reason>"

### CI and pre-commit

A project that wants the check in CI installs the verifier at a release tag and
checks the whole project. CI needs read access to the private repository. Exit 1
or 2 blocks the merge:

```bash
pipx install "git+https://gitlab.com/slostack/slo-verifier.git@vX.Y.Z#subdirectory=python"
slo-python-verifier verify src tests
```

Pre-commit uses a local hook with `entry: slo-python-verifier verify src tests`,
`language: system` and `pass_filenames: false`.
