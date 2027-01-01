# Changelog

## [Unreleased]

## [0.46.1] — 2027-01-01

Changes since v0.46.0. Run `slo update` to get them.

### Fixed

- **Startup notices retain their complete text.** A startup notice could wrap to a second row
  after its initial measurement, leaving the timestamp or final sentence unpainted. Notices now
  use stable inner-width geometry, and follow-to-bottom lands again when that later layout
  increases the scroll range. The TUI remains asynchronous: rendering schedules another refresh
  rather than sleeping or blocking its event loop.
- **The mounted OpenRouter paint check is deterministic.** It waits for the actual compositor
  output with a bounded condition and uses the transcript's own follow command instead of
  invalidating that command's pending scroll.

### Changed

- **A new session opens with the Slo logo**, centred above the version, a short tip and
  the licence line. It stays until the first message and returns with `/new`. The long
  startup paragraphs are gone; the title and status bars already show the session, model
  and reasoning level.
- **"Preparing model catalog" is replaced by its result** instead of leaving both lines.

## [0.46.0] — 2026-12-28

Changes since v0.45.0. Run `slo update` to get them.

You can now message the agents of a workflow that the "Ongoing workflow tasks" list
shows as one line. The list does that when more than five sub-agents are unfinished.

The workflow visualizer, `slo visualize`, is new. It uses the same list and dialog as
the main app, so you can message agents from it too.

### Changed

- **Enter or a click on a workflow's line opens its orchestrator's dialog**, with the
  box to send it a message. Before, it opened the read-only visualizer.
- **Ctrl+G opens the visualizer** of the highlighted workflow.
- **The orchestrator stays listed until its sub-agents finish**, even if it completed
  before them.
- **`/workflows tui dismiss` hides only workflows whose orchestrator has ended.**
  Running workflows stay in the list.
- **`slo visualize` shows the main app's list, with a row for every agent.** Below it, a
  preview follows the highlighted agent and keeps your place when it refreshes.
- **`d` shows an agent's error output, which is now hidden at start.** The list marks
  failed agents that have some.
- **The main app's dialog says when the message queue is unavailable.** You can still
  read, and it keeps trying.
- **`--detail-format` is accepted but has no effect.** Old scripts keep working; for
  `markdown` and `html` the command prints a line that says so.

### Added

- **Right shows a workflow's sub-agents below its line, and Left hides them.** Enter or
  a click on a sub-agent opens its dialog, where you can message it.
- **The running orchestrator stays readable while you scroll.** When its row is scrolled out of
  view above its sub-agents, one line above the list repeats it. A click on that line
  opens the orchestrator's dialog.
- While a workflow is shown as one line, the list's heading names these keys.
- **Enter or a click in `slo visualize` opens the main app's dialog,** where you can
  message the agent. The visualizer sends under its own name in the message queue, so
  the main app's dialog does not list those messages.
- **`i` in `slo visualize` shows an agent's details:** how it was started and how it ended.
- **`slo visualize --theme slo-dark | slo-default` chooses the colours.** A visualizer
  that the main app opens uses the theme you chose with `/theme`.

### Removed

- The old visualizer module, `src/tui/headless_workflow_visualizer.py`, and its keys: `o`
  and `v` (use `i`), `t`, and Ctrl+arrow to resize the panes.

### Known limits

- "Abort child…" is disabled in the visualizer. Abort a sub-agent from the main app.
- Error output includes ordinary progress lines, so most failed agents are marked as
  having some.

### Internal

- Five tests that failed on busy CI runners no longer depend on the machine's speed.

## [0.45.0] — 2026-12-26

Slo is a coding agent for the command line. This release prepares it for the new
database checks of its language verifiers: the agent now shows you what they find and
leaves the decision to you.

Compared with 0.44.0, only the instructions the agent follows (its skills and
workflows), their tests, the README and the version number changed. Slo's program code
is the same.

### If you do not have 0.44.0 yet

Version 0.44.0 has a git tag, but its release pipeline stopped at the test job. So no
GitLab release was created, and the installer at `https://get-slo.sh/install.sh` stayed
on 0.43.0. `slo update` installs the newest git tag, so it could already give you
0.44.0. Run `slo --version` to see which one you have.

- **0.44.0:** you already have its changes. Only the changes below are new.
- **0.43.0 or older:** you also get the changes of 0.44.0: code blocks in `/sidebar`,
  full-screen dialogs with Ctrl+F, and finished sidebars leaving the workflow list. See
  the [0.44.0 notes](https://gitlab.com/core-27/slo/-/blob/v0.44.0/slo/CHANGELOG.md).

### How to update

First update Slo, then the verifiers you have installed:

```bash
slo update
slo verifier update
```

`slo verifier update` reinstalls each installed verifier at its latest release. After
the output of the install tools, it prints one line for each verifier:

```text
slo-python-verifier updated: 0.3.0 -> 0.4.0
slo-golang-verifier updated: 0.3.0 -> 0.4.0
slo-typescript-verifier updated: 0.3.0 -> 0.4.0
```

A verifier you have not installed is left alone and shown as `skipped (not installed)`.

### Background: database checks in the verifiers

A verifier is a separate, optional program that reads a project's source files and
reports, the same way every time, where the code breaks Slo's coding rules. Each report
is called a finding and has a code. Version 0.4.0 of the three verifiers
(`slo-python-verifier`, `slo-golang-verifier`, `slo-typescript-verifier`) adds database
checks:

| Codes | What they look at |
|---|---|
| `DB001`–`DB006` | Tables, keys, names and indexes in schema files |
| `CH001` | ClickHouse tables: the storage engine, and the sort key (the order rows are stored in) |
| `QRY001`, `QRY002` | Queries: a limit on list reads, no read for each item of a loop |

These checks are off until a project adds at least one `[[database.source]]` block to
its settings file, `.slo/verify.toml`. The
[verifier README](https://gitlab.com/slostack/slo-verifier/-/blob/main/README.md)
explains the settings. That repository is private, so you need access to read it.

### SQL and Prisma files are now checked

Slo's coding workflows have a step called Language Evals. It runs the verifiers on the
files that changed, after the code is written and tested and before it is reviewed.

- Changed `.sql` and `.prisma` files now go to every verifier that a
  `[[database.source]]` names with `verifier = "<language>"`.
- Without a `[[database.source]]`, these files are left out, as before.

### Database findings are your decision

A finding with a code that starts with `DB`, `CH` or `QRY` is about your data and
product, so the agent does not fix it on its own.

- The agent shows the finding and asks: fix the design, or accept it with a reason?
- **Fix:** the agent makes the change you described.
- **Accept:** the agent adds one `slo: ignore[...]` comment with your own words. It
  never writes a reason itself.
- **Nobody to ask:** the agent changes nothing for these findings. The workflow stops
  and reports each one as `awaiting the user's decision`. This is not a pass.
- The agent never edits a baseline, the file that lists old findings a project has
  chosen to hide, and never runs `--write-baseline`, the option that writes it.
- The agent asks before it turns on `partition_key`, the setting that requires a
  partition key column (it says which part of the data a row belongs to) in every table.
- A "Database decisions" list goes to the code review and into the final summary.

The Code-Test-Review and GitLab Code-Test-Review workflows follow these rules. All other
findings still go back to the coding step to be fixed.

### New test recipes

A recipe is example test code the agent can adapt to your project.

- **Query plan and query count**, in the Python, Go and TypeScript domain-service test
  skills. A plan test proves that a query uses its index. A count test proves that a
  list makes the same number of reads for 1 row as for 20.
- **Sort key use**, in the `build-clickhouse-features` skill. The test proves that
  ClickHouse uses the sort key to skip data. The example was run on ClickHouse
  26.3.77.6.

### New review items

The `review-feature-code` skill has a new "Database and caching" checklist:

- The design says what is cached, or why nothing is.
- A BRIN index (a small PostgreSQL index) is used only where rows are stored roughly in
  the order of the indexed column.
- The ClickHouse sort key fits the queries the code really runs.
- Every accepted database finding was the user's decision.
- The database baseline only gets shorter.

The Python `code-review-rules` skill points to this checklist for database findings.

### README

- New section 1.6, "Language Verifiers": what they are, what each needs, how to
  install and update them.

### Changed behavior

- **Projects without database settings:** nothing changes. `.sql` and `.prisma`
  files are left out and the verifiers run no database checks.
- **Projects with database settings:** database findings wait for you instead of going
  back to the coding step. A run with nobody to ask stops at Language Evals when a
  database finding is left.

### Known limits

- The database checks need verifier 0.4.0 or newer. Run `slo verifier update`.
- The Language Evals step finds `[[database.source]]` and `verifier = "..."` lines
  by text. It does not read the settings file in full.
- The new test recipes are text to copy. Slo does not run them for you.

## [0.44.0] — 2026-12-26

Changes since v0.43.0. This release lets `/sidebar` take pasted code, adds a
full-screen view for sidebar and progress dialogs, and removes finished sidebars
from the workflow list.

### Sidebar — code blocks

- `/sidebar` accepts fenced Markdown code blocks (three or more backticks, or
  `~~~`). The code reaches the sidebar exactly as typed, with its line breaks and
  indentation, and only your question becomes the subject.
  - Several quotes and code blocks may be combined, up to 8,192 bytes together.
  - A `>` inside a code block stays code.
  - The opening fence must start on its own line.
- A refused `/sidebar` draft shows a notice that says why, with the size and the
  limit when the text is too long. The draft stays in the editor.

### Full-screen dialogs

- Ctrl+F switches a sidebar or a workflow progress view between full screen and its
  normal size. It also works while you type, and the draft is kept.
- A dialog always opens at its normal size.

### Workflow list

- An ended sidebar leaves **Ongoing workflow tasks** after 30 seconds. Workflows it
  started stay listed while they run.
- Sidebars from earlier runs are no longer listed when a session is opened.

### Fixes

- A `/sidebar` draft with a long code block no longer appears to do nothing on Enter.
  The code was counted as part of the subject, which has a 512-byte limit.
- Short code blocks no longer lose their line breaks and indentation.

### Changed behavior

- The terminal UI can no longer reopen a sidebar once its row has left the list. Its
  stored history is not deleted.

## [0.43.0] — 2026-12-26

Changes since v0.42.0. This release adds commands that install and update the
Python, Go and TypeScript verifiers, runs them as their own workflow step
(spec 121), and keeps the terminal UI's workflow list short and cheap to refresh
(spec 123).

### Language verifiers

A verifier is a separate program that checks Slo's coding rules the same way every
time. Slo installs it from the latest release tag of the `slo-verifier` repository.

| Command | Needs on `PATH` |
|---|---|
| `slo install slo-python-verifier` | git, pipx |
| `slo install slo-golang-verifier` | git, go |
| `slo install slo-typescript-verifier` | git, npm, Node.js 22.12 or newer |

- The Go and TypeScript verifiers are now installable. They are built from the
  release tag and placed in `~/.local/bin`; they do not need pipx.
- `slo verifier update` covers all three. It reinstalls each installed verifier at
  the latest release and skips the ones that are not installed.
  `slo verifier update <name>` updates one.
- A missing program is named in the error, and the command exits with code 1.

### Workflows and skills

- The code-test-review workflows have a new step, **Language Evals**, between
  Code + Test and Code Review. It runs the verifier of each changed language on the
  changed files.
  - Findings go back to Code + Test. A verifier that cannot run stops the workflow.
  - A verifier that is not installed is reported as
    `<verifier> not present, evals skipped`, and the workflow goes on.
- Python skills now name the check that proves each rule, and `skills/INDEX.md`
  lists those checks. The reviewer skips a rule only when its check is proven for
  that file.
- Skill examples that broke these rules are corrected: JWT claims are written inside
  `jwt.encode(...)`, and tests use `flush()` instead of `commit()`.

### Terminal UI — workflow list

- **Ongoing workflow tasks** no longer keeps every finished row:
  - a completed sub-agent leaves after 5 seconds, a completed workflow after 30;
  - failed and aborted work stays until `/workflows tui dismiss`;
  - workflows that had already ended when the session was opened are not listed.
- With more than 5 unfinished sub-agents, the list shows one line per workflow with
  its counts, until no workflow is running. Failed sub-agents stay counted there.
- Enter or a click on such a line opens the visualizer for that workflow, even with
  `SLO_AUTO_VISUALIZE=0`. A line marked `[retained batch]` opens that batch's
  progress view instead.
- Hiding a row changes only the display. The work itself is not affected.

### Fixes

- Typing no longer freezes every few seconds in sessions with many workflows. A
  refresh now repaints only the rows that changed, and the spinner no longer lays
  out the whole screen.

### Known limits

- The Go and TypeScript verifiers need `slo-verifier` v0.3.0 or newer, which is what
  `slo install` picks up as the latest release.
- The `slo-verifier` repository is private, so installing needs read access to it.
- `slo verifier update` without a name also needs pipx, because it checks the Python
  verifier first.
- Run the Language Evals step from the module or project root. It sees only changed
  files in the folder it runs in and below.
- The Language Evals step does not send `.vue` files to the TypeScript verifier.
- `slo install` and `slo verifier` are now commands. To open a folder with one of
  those names, use `slo ./install` or `slo ./verifier`.

## [0.42.0] — 2026-12-23

Changes since v0.41.0. This release adds the `slo mcp` commands for adding and
managing MCP servers, and makes third-party MCP tools work with far more servers
(spec 121).

### MCP servers

- `slo mcp add --transport http <name> <url>` checks that the server answers
  before it saves anything, and never starts a browser sign-in.
  - A server that needs no sign-in is connected at once.
  - A server that uses OAuth is saved with the status `needs_login`. Run
    `slo mcp login <name>` to finish.
  - A static token can be given with `--header "Authorization: Bearer <token>"`
    or, safely, with `--token-prompt` (a hidden prompt). `--header` is visible in
    `ps` and shell history, so prefer the prompt.
  - The token is checked before anything is stored. A token the server rejects
    fails with `mcp_api_token_rejected` (exit code 3) and saves nothing.
- `slo mcp list` shows every saved MCP server in a table: name, transport, URL,
  auth, status, tools and credentials.
- `slo mcp get <name>` shows one server, its status, and where its credentials
  are looked up (store, database path and connection id). It never shows the token.
- `slo mcp login <name>` signs in with the existing OAuth flow (PKCE and dynamic
  client registration), or replaces the token of a token server.
- `slo mcp logout <name>` deletes this machine's stored tokens and keeps the
  server saved.
- `slo mcp help [command]` shows help for the group or one command.
- `slo connect --mcp-http` now builds its configuration the same way as
  `slo mcp add`, so both give the same result.

### Upgrading

- The connectors database moves to schema v2. It adds the `none` auth method, the
  `needs_login` status, and an empty credential row for servers that have none yet.
- An existing v1 `connectors.db` is upgraded automatically, once, the first time
  it is opened. Before that, Slo writes a private copy
  (`connectors.db.pre-v2-<UTC timestamp>`, mode 0600) next to it. Slo never
  overwrites or deletes that copy. If the copy cannot be made, the upgrade stops
  with `schema_backup_failed` and the database is left unchanged.
- Nobody has to sign in again after the upgrade.
- The copy holds secrets in plain text, like the database itself. Delete it when
  you no longer need it.

### Fixes

- Tools from third-party MCP servers are no longer rejected for ordinary JSON
  Schema. Slo now accepts any valid Draft 2020-12 object schema whose `$ref`s are
  local and whose nesting is at most 8 levels deep. `additionalProperties: true`,
  `format`, `allOf`, `default` and similar keywords now work. Arguments are still
  checked against the full schema before every call.
- One unusable tool no longer fails the whole server. Slo skips it and prints a
  warning on stderr:
  `connector warning: skipped MCP tool "<name>": unsupported_input_schema (<reason>)`.
- FastMCP servers whose tools take `dict[str, Any]` or `datetime` arguments now
  connect and work.
- Built-in connectors keep their strict schema rules.

### Notes

- Slo now depends on `referencing` (>=0.37.0, <0.38.0).
- `MCP_ADAPTER_REF` is removed; MCP servers use the generic MCP adapter.

## [0.41.0] — 2026-12-23

Changes since v0.40.2. This release adds the latest Claude, OpenAI and Kimi models,
with Claude models available through `claude-bridge` (spec 122).

### New Claude models

- Claude Opus 5.6, Sonnet 5.6, Fable 5.2, Fable 5.1, Mythos 5.2, Mythos 5.1, Opus 5
  and Sonnet 5 are available as `claude-bridge:` routes, each sending the model's
  official ID with a 1,000,000-token context window.
- The same models are also available as direct Anthropic entries (API key or
  Claude Code sign-in), with a 1,000,000-token window and 128,000 max output.
- Direct `claude-fable` now plans with a 1,000,000-token window instead of 200,000.
  It still sends `claude-fable-5`.

### New OpenAI models

- `gpt-6.3-astra`: 922,000-token context (OpenAI's maximum input), 128,000 max
  output, by API key or ChatGPT sign-in.
- `gpt-5.6-cyber`: 272,000-token context (OpenAI's maximum input), 128,000 max
  output, by API key only.

### New Kimi models

- `kimi-k3.1-pro` and `kimi-k3.1-pro-highspeed`: 1,048,576-token context, 131,072
  max output. They send Kimi Code's IDs, `k3.1-pro` and `k3.1-pro-highspeed`.
- `k3.2-flash`: 1,048,576-token context, 32,768 max output.
- All three support the `low`, `high` and `xhigh` reasoning levels; `xhigh` is sent
  as `max`.

### Fixes

- ChatGPT-sign-in models each get their own HTTP connection. Closing one model no
  longer breaks later requests with "client has been closed".
- A sidebar test no longer fails at random. It sampled the sidebar's phase and
  could read "ready" after the next turn had already finished, when "ready" is
  correct. It now records every phase the sidebar hands the view until the typed
  message starts its turn, so a wrong "ready" is always caught and a correct one
  never is. The sidebar itself was already correct.

### Known limits

- Anthropic serves Mythos models only to verified organizations; other accounts
  get an access error.
- `claude-bridge:claude-fable-5-2` and `claude-bridge:claude-mythos-5-2` may fail
  until the bundled Claude CLI recognizes those IDs.
- When the Claude CLI refuses a model, the bridge currently reports "Malformed or
  unfinished Claude response" instead of an access error.

## [0.40.2] — 2026-12-18

Changes since v0.40.1. This release turns the sidebar into a full Slo session, shows
Claude's thinking, and fixes turns that could not be stopped cleanly (spec 120).

### The sidebar is a full Slo session

- `/sidebar` opens a session with the same tools, prompt, plugins, history replay
  and compaction as the main session. Only its conversation is separate: it starts
  with one copy of recent parent exchanges, and nothing returns to the parent
  unless you press **Send to parent**.
- The sidebar shows its work live, like the main conversation: thinking, tool
  calls with their output, the answer, the reason a turn failed, and an activity
  line with the current step, elapsed time and amount received.
- Enter steers a running turn. Escape stops the turn and returns unsent text to the
  editor; it ends the sidebar only when nothing is running.
- A sidebar owns the workflows it starts. They are listed below it in **Ongoing
  workflow tasks** and keep running if the sidebar ends first.
- A sidebar now needs the message queue, as the main session does. It shows a
  notice and does not start when the queue is unavailable.

### Fixes

- Claude models now return their thinking text, in the main session and in sidebars.
- A complete Claude answer made of several text blocks is no longer reported as
  "Claude result contradicted streamed text".
- When Claude's safety filter stops a response, the error says so.
- An answer that contains tool calls written as text is flagged: none of them ran.
- Stopping a turn, or a command timing out, now also ends the command's background
  children, even after its shell has exited.
- Ctrl+C in a sidebar no longer stops the parent's turn or quits Slo.
- Building a session's agent no longer blocks the terminal UI.
- Workflow progress no longer hides text that looks like HTML tags.

## [0.40.1] — 2026-12-18

Changes since v0.40.0. This patch release stops background shell commands,
workflows and sub-agents from reading the terminal you type into (spec 119).

### Fixes

- Shell commands run by agents no longer inherit the user's terminal stdin
  (spec 119.a.1). The bash tool spawns commands with `stdin=/dev/null`, so a
  background command that prompts (e.g. `psql` asking for a password) gets end
  of input and ends at once instead of taking key presses meant for the Slo
  prompt until its timeout. Piped and redirected input (`echo y | cmd`,
  `cmd < file`) is unaffected, and the tool description now tells agents that
  commands run without input.
- Launched workflows, resumed workflows and sub-agents also start with
  `stdin=/dev/null` (spec 119.a.2), so nothing they start can reach the
  keyboard. Messages, results, abort and resume are unchanged; test spawn
  stand-ins for `RelaunchSpawn` and `ManagedAgentSpawn` now take a required
  `stdin` argument.

## [0.40.0] — 2026-12-16

Changes since v0.39.0. This release lets Slo Desktop open read-only files that are
outside the session worktree, on the node that runs the session (spec 11).

### Desktop — read-only files outside the worktree (MR !215, spec 11.a.2)

- New `node_file_read` helper operation. Slo Desktop can open a file anywhere on
  the session's node, read-only, under the node account's own OS permissions. It
  has no write path, and `workspace_read` stays confined to the worktree.
- The request takes an absolute POSIX path (no `~`, no control characters) and
  optional byte bounds. The reply is the same chunk shape as `workspace_read`; its
  `path` is the canonical absolute path, so symlink aliases open the real file.
- Only regular files up to 5 MiB are served. Directories, FIFOs, sockets and
  devices are refused with `not_a_file`; larger files with `file_too_large` (no
  partial prefix is returned).
- The file is resolved once and read through held descriptors. A file that is
  swapped or changes during the read is refused with `file_changed`.
- New fixed error code `file_permission_denied` ("Permission denied."). Every
  refusal uses a fixed message with no path and no OS error text.
- `workspace_read` now reports an OS permission error as `internal_error` with the
  fixed message "Permission denied." instead of an unhandled error.

### Tests

- The scroll-anchor and reserve-budget tests now wait on real state instead of
  runner speed (MR !214), which makes CI less flaky.

## [0.39.0] — 2026-12-16

Changes since v0.38.1. This release adds sidebar discussions to the terminal UI
(spec 118). You can ask a side question about the current answer in a separate
session without adding it to the main conversation's context. Progress modals now
show which session, model and parent you are looking at.

### TUI — sidebar discussions (specs 118.a.2 and 118.a.3)

- New `/sidebar <subject>` command, with an optional quoted excerpt from the
  answer. It opens a sidebar discussion in a modal while the primary session keeps
  running behind it.
- A sidebar is a second session that runs in the TUI process. It is not a
  subprocess or a workflow. It uses the primary's routed model and effective
  reasoning, fixed when the sidebar opens; later model changes in the primary do
  not affect it. It has no tools, plugins, project files or native continuation.
- When the sidebar opens, it copies recent completed exchanges from the primary's
  history once: newest first, capped at 24,576 bytes (about 6,000 tokens). No
  summarizer call is made. An existing compaction summary is reused only if it
  fits. The primary is never paused, locked or read again.
- Escape ends the sidebar; there is no minimize. The ended discussion appears in
  **Ongoing workflow tasks** as a `[Sidebar] <subject>` row and reopens read-only.
- **Send to parent.** Nothing returns to the primary unless you press **Send to
  parent** on a completed answer. That queues one attributed prompt on the existing
  channel queue, in normal FIFO order. The message id is a deterministic uuid5, so
  a retry cannot create a duplicate. A failed send can be retried, and deliveries
  still pending are recovered.
- The `/sidebar` command, refused drafts and sidebar turns never enter the
  primary's transcript, queue or slash recall.
- Manual `/compact` runs as a retained background task, so the key handler no
  longer waits for compaction.
- A single shared splitter, `split_command_token`, now separates a slash command
  token from its arguments. The router, suggestion engine, sidebar intake and
  channel command runner all use it.

### TUI — progress modal headers (spec 118.a.1)

- Every progress modal shows **Session ID**, **Model** and **Parent Session ID**.
  Workflow children also show **Subagent Task**; sidebars show **Sidebar
  Subject**.
- `MinimizeProgressDAO` is renamed to `DismissProgressDAO`.

### Channels, Desktop and CLI

- Slash commands can be marked TUI-only. The channel command runner refuses one
  with "This command is available only in the terminal UI." before anything is
  recorded. The Desktop helper's command catalog no longer lists TUI-only commands,
  so `/sidebar` is not offered there.
- Session metadata records sidebar lineage: a `sidebar` block and the parent
  session id. Desktop session listings hide sidebar sessions. The deletion view
  lists each sidebar under its parent and treats it as running while the parent
  runs, so deleting a session also deletes its sidebars and a running one is
  refused.
- `slo --resume` refuses a sidebar session with exit code 2 and points you to the
  parent's `[Sidebar]` row.
- A new adapter-only check, `matches_envelope`, confirms that a stored channel
  message carries exactly the envelope being re-sent before a sidebar delivery
  counts as already queued.

### Tests

- New suites for the progress headers, the sidebar discussion, its lifecycle and
  boundaries, Send to parent and delivery recovery. They check that the sidebar has
  no tools, that the fork stays within its cap, and that only Send to parent
  reaches the primary.
- The existing workflow progress, slash registry, session, resume-precedence and
  Desktop deletion tests are updated for the new headers, the `DismissProgressDAO`
  rename, TUI-only commands and sidebar lineage.

## [0.38.1] — 2026-12-15

Changes since v0.38.0. This patch release stops Claude bridge runs from failing when
a tool argument contains a Unicode escape.

### Fixes

- Claude bridge: a run no longer stops with "Malformed or unfinished Claude response"
  when the model writes a literal Unicode escape (a backslash, `u` and four hex
  digits) in a tool argument (MR !211). The Claude CLI decodes these escapes before it
  returns the tool call, and Slo treated the changed text as a protocol error. Slo now
  accepts exactly that rewrite, in both the echoed response and the tool callback. Any
  other difference in the arguments, the tool name or the call ID is still refused.

### Diagnostics

- Claude bridge protocol errors now log a fixed reason code,
  `claude_bridge protocol_error reason=<code>`. The log line contains no message or
  tool content.

### Tests

- The desktop language-server, worktree cancellation and git-deadline tests now wait
  on real process state instead of fixed delays, which makes CI less flaky.

## [0.38.0] — 2026-12-15

Changes since v0.37.0. This release adds language servers and code navigation for
Slo Desktop, and lets the desktop helper manage project folders, worktree files and
sessions on a node.

**Compatibility:** Slo Desktop v0.43.0 language servers need Slo v0.38.0 or later.

### Desktop — language servers and code navigation (MR !206, specs 07.a.3 and 07.a.4)

- New `language_servers_status` helper operation. It reports a catalog of two
  servers: basedpyright (Python) and gopls (Go). vtsls (TypeScript) is dropped; a
  request naming `vtsls` or `typescript` is refused like any unknown value (exit 2).
  The contract is `proxy_protocol` 1 and `catalog_version` 1.
- New `slo lsp-proxy` command. It speaks LSP framing (Content-Length headers), maps
  server and launch failures to fixed error codes, and runs each language server in
  its own owned process group: stop sends SIGTERM, waits, then SIGKILL. A silence
  watchdog stops servers that stop responding, a per-key lock allows only one owner
  per server instance, and on Linux a parent-death signal stops the server if the
  proxy dies.
- New `slo lsp-install` command. It installs a catalog server through an installer
  and step runner and prints progress lines, each capped at 4,096 characters
  including the "…".
- Go-to-definition into library code: the proxy answers a proxy-local
  `slo/readExternalFile` request. Library roots are derived from the toolchain:
  the Python standard library, the virtualenv's site-packages, basedpyright's
  bundled stubs, GOROOT/src and GOMODCACHE. `ExternalSourceConfinement` only
  allows reads under those roots. A GOROOT of `/` is refused
  (`goroot_mismatch`).
- `read_chunk_from_file` was extracted from the workspace service and is shared by
  worktree reads and external library reads. Worktree reads behave as before.
- Some process-cleanup checks (parts of A28 and A29) are Linux-only; they are
  skipped on macOS and run at release gate G.3.
- RESEARCH.md records the process-cleanup recipe, its residual risks (07.a.3) and
  the library-read design (07.a.4).

### Desktop — workspace entries, deletion, folder check and remote stop (MR !205)

- New workspace entry operations: `workspace_create_file`,
  `workspace_create_folder`, `workspace_rename` and `workspace_delete`
  (mode `trash` or `permanent`). Every entry is resolved relative to an open
  directory handle, so a swapped symlink cannot escape the worktree. Rename never
  overwrites an existing entry. Trash deletes go to the node Trash and are recorded
  as tombstones. `atomic_write` uses the same confined write path.
- Session deletion: `session_delete`.
- Project folder deletion: `project_folder_delete_preview` and
  `project_folder_delete`. The target must be a direct child of the managed root
  (checked by real path), and folders with running sessions are refused.
- New `project_folder_check` operation (spec 08.a.1). It shares the existing-folder
  rule with project folder create; its messages are fixed and contain no paths.
- Remote stop: `session_host_shutdown` is forwarded to the host that owns the
  session.
- Symlink loops and similar filesystem errors map to fixed errors, so no filesystem
  path leaks into logs or responses.
- Desktop counterpart: slostack/slo-desktop MR !14 (slo-desktop v0.40.0).

### Desktop — project folders, workspaces and Git worktrees (MR !204, spec 04)

- New project folder operations on the desktop helper: `project_folder_create`,
  `project_folder_get`, `project_folder_get_startable` and `project_folder_list`.
  A project folder is a plain workspace or a Git worktree, provisioned and recorded
  in a registry on the node.
- New fixed errors: `project_folder_busy`, `project_folder_kind_unsupported`,
  `project_folder_conflict`, `project_folder_snapshot_changed` and
  `project_folder_unavailable`.
- Live sessions now carry a display label taken from the session name, the topic
  or the first line of the first user message (up to 80 characters), with
  "Untitled discussion" as the fallback.

### Fixes

- Channel delivery: settling an aborted run no longer overwrites a resume queued
  with `/queue`. An abort in a later run can still pause the queue.
- herdr: if the 2-second close budget runs out during the optional display clear
  after a confirmed release, the close result stays "safe" instead of becoming a
  lasting "uncertain".
- Desktop helper: on Python 3.11 the project folder provisioner could swallow the
  shutdown cancel, so `close()` hung and the helper never exited. It now uses
  `asyncio.timeout` and checks for cancellation before taking the next job.

## [0.37.0] — 2026-12-10

Changes since v0.36.1. This release teaches agents to draw trading charts and lets
Slo Desktop show images from a worktree.

### Skills

- New `present-as-trading-chart` presentation skill. It describes the chart
  contract the Slo Desktop renderer accepts and ships five fixture-backed examples:
  candles with volume, an equity curve, an option payoff, a P&L baseline and a
  yield curve. The skill is listed in the skill index and the README count.

### Desktop

- The desktop helper's `workspace_read` accepts `include_binary` (MR !202). When
  true, it returns the bytes of binary files, so Slo Desktop can display worktree
  images. It defaults to false, so existing callers are unchanged.

## [0.36.1] — 2026-12-08

Cumulative changes since v0.35.1, the last published release. This includes the
features prepared for v0.36.0 and a fix for installer verification on cold runners.

### Installer verification

- Ordinary tests keep the 120-second watchdog. Docker installer cases now get
  65 minutes each (90 minutes per image job); hosted installer smoke cases get
  40 minutes (60-minute job). Direct pipx recovery gets 70 minutes per case and
  165 minutes for the pip and uv cases together, including setup and wheel builds.
- The release jobs print `CI_JOB_TIMEOUT` so operators can see when a runner cap
  cuts those budgets short. Linux verification remains required; the macOS smoke
  remains disabled. These changes do not relax the installer checks.

### Models and context

- Select `gpt-6.1-terra`, `gpt-6.2-astra`, or `gpt-6.2-sol` on the OpenAI API-key
  or Codex OAuth path. All three advertise a 1,050,000-token catalog window and
  default to medium reasoning. With reasoning off, Terra sends `none` with an API
  key and `low` with OAuth; Astra and Sol send `low` on both paths. The TUI shows
  the effort the built client will actually use, even after an auth change.
- Codex OAuth requests omit unsupported output caps and protect model and reasoning
  settings from call-time overrides. API-key requests retain their output limit.
- Kimi K3 now uses a 1,048,576-token window and compacts at 471,859 persisted
  tokens (45%). The smaller K2 models keep their previous 70% threshold.
- **Claude context windows.** The Claude bridge used a 200,000-token window for
  every model. It now uses Anthropic's documented defaults by model: 1,000,000
  tokens for Opus 4.8 and 5.5, Sonnet 4.6 and 5.5, Haiku 5.5 and Fable; 200,000
  for Haiku 4.5 and unrecognised identifiers. Automatic compaction on 1M models
  now starts at about 700,000 estimated history tokens instead of 140,000.
- **Unreadable tool input from Claude.** A tool call whose input was not valid
  JSON ended the turn with "Malformed or unfinished Claude response". The bridge
  now skips the call the Claude CLI already refused, so the model's retry runs.
  Five such responses in a row still fail the turn, as `tool_input_malformed`.

### Terminal, channels and configuration

- Streaming answers and reasoning are rendered incrementally instead of recompiling
  the entire response on each update. Ctrl+Shift+F runs `/queue force 1` without
  submitting or clearing the current draft. A regression test covers the settings poller
  recording a history line before preparation finishes.
- Channel and schedule commands gained JSON interfaces for scripts. The bundled
  self-awareness skill explains how to message other sessions, listen for replies,
  and pair channels with schedules for notifications.
- Settings saved in `~/.slo/settings.json` apply across processes on the same
  node; environment variables still win. Blank global instruction files are skipped. Put persistent user
  instructions in `~/.slo/ALWAYS_FOLLOW.md` to include them last in every prompt.

### Desktop and reliability

- Slo Desktop moved to its own repository, `slostack/slo-desktop`. This release
  retains the Python helper operations for worktree reads, verified atomic saves,
  Git status and HEAD comparisons, slash commands, settings and skills. The
  Electron app and its macOS DMGs are released separately from the CLI.
- Before the split, Desktop gained foldable code snippets, Unified and Split diffs,
  sub-agent tabs, Markdown prompts, per-node slash autocomplete and a Settings page.
  Its Monaco editor opens local and SSH worktrees with Quick Open, Git change
  markers, HEAD comparisons and a conflict banner when a save would overwrite changes.
  Desktop’s `build-dmg.sh` packages ad-hoc signed Apple silicon and Intel builds.
  Those DMGs were not notarized, so macOS asked users to confirm the first launch.
  The app reads the login shell’s PATH when launched from Finder.
- Connector session leases now distinguish slow startup from actual lock contention:
  cold starts get up to 10 seconds, while a held lock still fails fast. Herdr's
  command deadline is configurable from 1 to 12 seconds.
- CI serializes full pytest runs across pipelines. Timing-sensitive tests now wait
  for observable state changes rather than assuming a loaded runner is idle.

## [0.36.0] — 2026-12-08

Changes since v0.35.1. This release expands model support, makes long streaming
answers cheaper to render, and adds machine-readable channel and schedule commands.

### Models and context

- Select `gpt-6.1-terra`, `gpt-6.2-astra`, or `gpt-6.2-sol` on the OpenAI API-key
  or Codex OAuth path. All three advertise a 1,050,000-token catalog window and
  default to medium reasoning. With reasoning off, Terra sends `none` with an API
  key and `low` with OAuth; Astra and Sol send `low` on both paths. The TUI shows
  the effort the built client will actually use, even after an auth change.
- Codex OAuth requests omit unsupported output caps and protect model and reasoning
  settings from call-time overrides. API-key requests retain their output limit.
- Kimi K3 now uses a 1,048,576-token window and compacts at 471,859 persisted
  tokens (45%). The smaller K2 models keep their previous 70% threshold.
- **Claude context windows.** The Claude bridge used a 200,000-token window for
  every model. It now uses Anthropic's documented defaults by model: 1,000,000
  tokens for Opus 4.8 and 5.5, Sonnet 4.6 and 5.5, Haiku 5.5 and Fable; 200,000
  for Haiku 4.5 and unrecognised identifiers. Automatic compaction on 1M models
  now starts at about 700,000 estimated history tokens instead of 140,000.
- **Unreadable tool input from Claude.** A tool call whose input was not valid
  JSON ended the turn with "Malformed or unfinished Claude response". The bridge
  now skips the call the Claude CLI already refused, so the model's retry runs.
  Five such responses in a row still fail the turn, as `tool_input_malformed`.

### Terminal, channels and configuration

- Streaming answers and reasoning are rendered incrementally instead of recompiling
  the entire response on each update. Ctrl+Shift+F runs `/queue force 1` without
  submitting or clearing the current draft. A regression test covers the settings poller
  recording a history line before preparation finishes.
- Channel and schedule commands gained JSON interfaces for scripts. The bundled
  self-awareness skill explains how to message other sessions, listen for replies,
  and pair channels with schedules for notifications.
- Settings saved in `~/.slo/settings.json` apply across processes on the same
  node; environment variables still win. Blank global instruction files are skipped. Put persistent user
  instructions in `~/.slo/ALWAYS_FOLLOW.md` to include them last in every prompt.

### Desktop and reliability

- Slo Desktop moved to its own repository, `slostack/slo-desktop`. This release
  retains the Python helper operations for worktree reads, verified atomic saves,
  Git status and HEAD comparisons, slash commands, settings and skills. The
  Electron app and its macOS DMGs are released separately from the CLI.
- Before the split, Desktop gained foldable code snippets, Unified and Split diffs,
  sub-agent tabs, Markdown prompts, per-node slash autocomplete and a Settings page.
  Its Monaco editor opens local and SSH worktrees with Quick Open, Git change
  markers, HEAD comparisons and a conflict banner when a save would overwrite changes.
  Desktop’s `build-dmg.sh` packages ad-hoc signed Apple silicon and Intel builds.
  Those DMGs were not notarized, so macOS asked users to confirm the first launch.
  The app reads the login shell’s PATH when launched from Finder.
- Connector session leases now distinguish slow startup from actual lock contention:
  cold starts get up to 10 seconds, while a held lock still fails fast. Herdr's
  command deadline is configurable from 1 to 12 seconds.
- CI serializes full pytest runs across pipelines. Timing-sensitive tests now wait
  for observable state changes rather than assuming a loaded runner is idle.

## [0.35.1] — 2026-12-01

Patch release with the fixes merged since v0.35.0: Claude bridge recovery,
the provider-progress watchdog, installation on Ubuntu 22.04 and Debian 12,
scheduler startup, channel settings history and CI synchronization.

### Changed

- **Provider-progress watchdog defaults.** The first-progress and idle limits
  (`SLO_PROVIDER_STREAM_FIRST_PROGRESS_TIMEOUT_SECONDS`,
  `SLO_PROVIDER_STREAM_IDLE_TIMEOUT_SECONDS`) now default to 1800 seconds instead
  of 300. The Claude bridge withholds a tool call's arguments until the call
  completes, so one large write could stream for more than five minutes with no
  progress and fail as a stalled provider, reported as "no events for 10800s".
  A genuinely stalled provider now takes up to thirty minutes to detect on every
  route; the environment overrides are unchanged.

### Fixed

- **Installation on Ubuntu 22.04 and Debian 12.** honker 0.5.0 publishes Linux
  wheels only for glibc 2.38 or newer, so pip found no installable
  `honker==0.5.0` on these distros and the v0.35.0 installer gates failed. The
  project package registry mirrors honker 0.5.0's unchanged PyPI files plus a
  `manylinux_2_28` x86_64 build of the same source. `install.sh` and
  `slo update` pass it to pip and uv as an extra index; set
  `SLO_PACKAGE_INDEX_URL` empty to resolve from PyPI alone. ARM hosts with glibc
  older than 2.38 remain unsupported.
- **Claude bridge after a reasoning or model change.** A failed bridge turn
  closes its adapter, and the next prompt replaces it. A `/reasoning` or model
  switch after (or during) the failed turn hid the closed adapter from that
  recovery, so every later prompt failed with "Claude bridge adapter is closed"
  until the session was rebuilt. The session now asks the agent built around the
  prepared adapter whether its bridge retired. Only cleanly closed bridges are
  replaced, as before.
- **Busy-note TUI test runtime.** The O2 note test held its model until after app
  exit, so shutdown waited out the provider watchdog (about 300 seconds per CI
  run). It now uses a tool boundary and finishes the run inside the app; the
  assertions are unchanged.
- **Scheduler startup under concurrent creation.** SQLite can reject the initial
  WAL journal-mode conversion immediately despite its configured busy timeout.
  Retry only that idempotent conversion on the database worker within one
  monotonic five-second contention budget, then restore the normal busy timeout
  before schema and command SQL. Retry only SQLite busy errors; preserve other
  failures and never replay a schedule transaction. Real subprocess-held-lock
  regressions cover release, timeout and reopen, cancellation rollback,
  independent-home responsiveness and malformed-database preservation.
- **Claude steering and transcript CI synchronization.** Wait until forced
  steering reaches the poller-owned inbox before releasing the native terminal,
  and wait for the correlated channel reply before asserting final transcript
  state. Exact dialogue, persisted tool-result and completion assertions remain;
  no production bridge or presentation behavior is changed.
- **Workflow viewer and lifetime CI synchronization.** Join repeated viewer-event
  tasks before checking outcomes, account for the existing retry guard after
  failed requests without allowing duplicate CLI splits, and hold the intended
  metadata/split command rather than unrelated mount lifecycle commands when
  testing admission cutoffs. Exact post-cutoff side-effect checks remain.
- **Portable test fixtures.** Resolve the synthetic native child's test imports
  explicitly from the checkout, covering relative, absolute and absent
  `PYTHONPATH` while preserving the production launch environment. Keep channel
  migration timestamps inside retention so normal pruning cannot erase the
  migration evidence as the calendar advances; separate retention tests remain.
- **Topic naming after reply settlement.** Schedule naming once per completed
  run only after its reply is accepted or its recipient is terminally closed.
  A reply committed before a failed return, or interrupted by poller stop, can
  retry settlement without scheduling naming twice. This guarantees one
  scheduling call, not eventual topic generation.
- **Settings command attribution and pending publication.** `/model` and
  `/reasoning` own the settings transition from admission through publication,
  retaining the command row ID and deep-copied before/after snapshots on failure
  or cancellation. Poller ticks skip occupied publication rather than blocking
  abort handling. Cancelled waiters release only their own admission count.
  Retained transitions reconcile SQLite before history publication; later
  settings mutations cannot overtake an unresolved transition.
- **Durable settings history recovery.** Deduplicate settings changes by request
  ID in active session history, preserving the original event and repairing
  metadata after an uncertain append. The filesystem operation retains its lock
  until its worker finishes even when the caller is cancelled. Tree history
  reloads the session's latest persisted entry after reconciliation: replaying
  A after B neither duplicates A nor makes the next event C a child of A.
  Existing tool-result parenting is unchanged. Regression tests cover real
  SQLite/JSONL recovery, metadata failure, cancellation, fresh store owners,
  original and new retry event IDs, and latest versus historical replay.
  These are single-store ordering guarantees, not cross-process locking,
  shutdown draining, archive-wide deduplication or process-crash recovery of
  in-memory pending transitions.

### Verification and boundaries

- The scheduler/CI follow-up passed the local full non-E2E gate with
  **14,472 passed, 3 skipped and 2 expected failures**. The
  channel/settings/history follow-up passed with **14,498 passed, 3 skipped and
  2 expected failures**, using four workers; its independent focused review
  passed **493 tests**.
- The v0.35.1 branch, rebased on main `2cf8006`, passed the local full non-E2E
  gate with **14,502 passed, 3 skipped and 2 expected failures** using six
  workers, with no tests deselected.
- The `v0.35.0` tag pipeline `3133692722` failed the Ubuntu 22.04 and Debian 12
  installation gates on `honker==0.5.0`, and its GitLab release was skipped.
  With the package index, the Docker installer smoke passed locally on both
  images, and the merge-request gate passed **14,507 tests** with none failing.

## [0.35.0] — 2026-11-30

Includes the connector framework, provider workflows and OpenRouter reasoning
updates from this branch, plus the scheduled-worker and desktop/session-host
features integrated from main since v0.34.0.

### Added

- **External account connectors.** A local registry and SQLite-backed lifecycle
  support Gmail, Google Drive and Docs, Telegram Bot API, and generic MCP tools.
  Gmail supports bounded search/read, draft creation, send and thread replies;
  Google Drive/Docs supports search/read and document create/edit; Telegram Bot
  supports known-chat lookup and confirmed text send/reply. Connector actions use
  explicit permission policies, confirmation, scoped credentials and lifecycle
  controls. The existing TDLib adapter remains available for legacy connections.
- **Scheduled prompts.** `slo schedule` stores schedules in SQLite and uses a
  shared worker for periodic, cron and one-shot runs, with session-channel
  delivery, lifecycle commands, reporting and retention.
- **Desktop session hosting.** The Python desktop helper exposes session
  discovery, history, settings, authentication and prompt delivery through the
  owned session host and local protocol.
- **OpenRouter diagnostics and reasoning compatibility.** Provider failure
  details are classified safely, supported reasoning variants are normalized,
  and conflicts are rejected before request submission. The established output
  budgets remain `min(reported, context // 2, 64,000)` or `min(8,192,
  context // 2)` when no output ceiling is reported; provider limits still apply.

### Verification and boundaries

- The default non-E2E test suite and local static gates remain release checks.
  Tagged GitLab pipelines additionally publish the version-pinned hosted
  installer and verify pipx recovery, the Debian/Ubuntu installer matrix and
  hosted Linux installation before creating the GitLab release.
- Connector adapters are covered by offline tests with real disposable SQLite
  and local provider test servers; no live Google, Telegram or MCP account/API
  compatibility is asserted here. The opt-in native TDLib ABI test was not run.

## [0.34.0] — 2026-11-26

This release includes the TUI presentation refresh merged since v0.33.0 and
clarifies existing CLI channel messaging usage.

### Added

- **Syntax highlighting for expanded tool output.** Tool arguments render as
  JSON; `read` results use file-aware highlighting, `grep` results highlight
  path and line prefixes, and recognisable diff or JSON output is highlighted.
  Failed calls, unknown formats and output over 200,000 characters remain plain.
  Text remains literal, copying is unchanged, and colours follow theme changes.

### Changed

- **Consistent semantic colours across both themes.** `slo-dark` remains the
  boot default, with `slo-default` as the quieter Tokyo Night alternative.
  Shared tokens style prompt borders, tool output, workflow selection and
  accented footer shortcut keys.
- **Workflow status is readable without relying on colour.** Rows display
  status words alongside their glyphs, distinguish running from completed work,
  and show focused or blurred selection bands with a stable left marker.

### Fixed

- **Theme stylesheet loading and resume startup.** Both themes define the same
  semantic variables, avoiding undefined-variable failures in `slo-dark`.
- **Header and footer visibility.** Removing borders that consumed their single
  display row restores workspace and session details and keyboard hints.
- **Workflow row selection and authentication selection colours.** Selected
  workflow rows are visible with contrast-checked text in both themes, and the
  authentication screen uses its dedicated selection tokens again.

### Documentation

- Explain how to discover sessions with `slo channel agents` and message them
  with `slo channel send`, including reply waits, forced delivery, timeouts and
  exit codes. Preserve the channel usage clarification in the v0.33.0 notes;
  these commands are existing functionality, not new in v0.34.0.

## [0.33.0] — 2026-11-24

First tagged release since v0.31.4. Includes the OpenRouter output-budget and
Fable Claude-route changes prepared in 0.32.0, plus the channel feature and
repository fixes below.

### Added

- **A shared channel queue** connects interactive sessions, CLI senders,
  orchestrators and child agents through SQLite. Prompts, forced steering, notes
  and correlated replies use participant identities and per-conversation ordering.
  Operators can use `slo channel agents` to discover open sessions and
  `slo channel send --to <id-prefix> "message"` to message one from a terminal;
  `--wait` prints the reply and `--force` steers the active run.
- **External adapter hosting and Telegram transport**, with adapter registration,
  attachment handling, user-to-agent attachment and outbound delivery retries.
  Delivery failures leave rows pending with per-user backoff; platform delivery
  is not an exactly-once guarantee.
- **Scheduled channel sending and legacy inbox import.** Readable pending and
  claimed file-inbox items are imported under their original message IDs. The
  importer preserves unreadable items rather than silently discarding them.
- **TUI queue controls and agent messaging**, including queued prompt editing,
  cancellation, forcing and visible send/recovery notices.

### Fixed

- **OpenRouter routes get a usable default output budget.** Routes with a
  reported output ceiling default to `min(reported, context // 2, 64,000)`;
  routes without one default to `min(8,192, context // 2)`. The factory
  enforcement ceiling and compaction summary cap use the same fallback, so
  these budgets are not rejected before the request leaves.
- **Existing cached catalogs heal without a refresh.** Old cached budgets are
  re-derived in memory from stored capability evidence without rewriting the
  cache or republishing an unchanged catalog snapshot. Operator overrides still
  win, malformed metadata fails closed, and non-OpenRouter providers are
  unchanged. OpenRouter may reject a budget an account cannot cover with HTTP
  402; an operator can lower `max_tokens`.
- **Fable bridge routes use native model IDs.** `claude-fable` maps to
  `claude-fable-5-1`; versioned routes use their own IDs. Invented Fable
  versions are rejected before a native process starts, and supported Fable
  routes keep adaptive thinking enabled.
- **Sub-agent cancellation is scoped to the current turn.** Aborting a child
  dispatch no longer permanently seals the session-owned pool; subsequent turns
  can dispatch children again while abort and teardown still join owned work.
- **Queued prompt controls coordinate with admission.** Cancellation and editing
  serialize against poller admission. A newer editor draft is preserved, uncertain
  mutations are reported, and a successful insertion is distinguished from later
  refresh or model-readiness failures.
- **Corrupt channel stores are preserved before replacement.** Startup checks
  SQLite integrity before migration, retains the corrupt database and sidecars,
  and reports the recovery path in the TUI. Recovery uses a bounded inter-process
  lock; ordinary lock/access errors are not treated as corruption.
- **Retention preserves reply references.** On open, settled rows older than
  30 days by creation time are removed only when no message references them.
  Repeated leaf deletion can drain expired acyclic chains. Pending rows, ancestors
  of retained rows and cyclic references remain; retention is not a hard size cap.
- **Repository shutdown joins owned work.** Open, close and operation admission
  share a lifecycle lock. Close drains admitted SQLite operations and retires its
  worker off the event loop before propagating cancellation. Explicit reopening
  creates a fresh worker. Cancelling a submitted operation does not undo a write
  that subsequently commits.
- **Existing parent-directory permissions are preserved.** Newly created database
  parents request mode `0700`; the database file uses `0600`.

### Ownership and compatibility

- `ParticipantDAO` owns conversation selection and the closed-inbox admission
  rule. Interactive durable inboxes retain non-operator agent/system messages
  while closed; closed workflow/child agents refuse new messages. Operator means
  any `user` participant, not just the local TUI user.
- Repository mapping uses named SQLite rows and explicit types; insertion helpers
  keep transaction ownership in the repository. These are internal changes, not
  new gateway APIs or serialized message fields. No schema migration was added;
  the channel feature's existing migrations reach schema version 3.
- Reply lookup returns the earliest correlated reply regardless of whether it is
  pending, accepted or cancelled. Lookup alone is not delivery authorization or
  acknowledgement.

### Verification and compatibility

- Real-SQLite repository tests cover expired accepted/cancelled reply chains
  across repeated pruning passes, while preserving pending rows and referenced
  ancestors. Lifecycle tests cover concurrent open/close and cancellation while
  SQLite work is blocked.
- The release keeps the existing channel schema at version 3; no database
  migration or serialized session-history change is required. External
  native-client and live-provider compatibility remain outside these tests.

## [0.32.0] — 2026-11-20

Changes since v0.31.4. Raises the default per-request output budget for
OpenRouter routes so reasoning-capable models can finish an ordinary coding
turn instead of ending with "Output limit reached" (bug 112), and routes the
Fable Claude bridge to real native model ids.

### Fixed

- **OpenRouter routes get a usable default output budget.** Routes whose
  catalog entry carries a reported output ceiling now default to
  `min(reported, context // 2, 64,000)` instead of the 4,096
  no-information floor. A route reporting 131,072 or 393,216 tokens now
  sends a 64,000 budget; reasoning effort spends from the same budget, so
  GLM-class models can reason and still answer.
- **Unreported OpenRouter routes default to 8,192.** When the catalog
  reports no output ceiling, the default budget is `min(8,192, context // 2)`.
  The factory enforcement ceiling and the compaction summary cap use the
  same fallback, so the default is never rejected before the request leaves,
  and a compaction request cannot exceed the enforced ceiling.
- **Existing cached catalogs heal without a refresh.** The persisted cache
  holds the old clamped budget, so cached OpenRouter entries re-derive their
  budget in memory from stored capability evidence on every read. The cache
  file is never rewritten on read, and repeated admissions of an unchanged
  old cache do not republish the catalog snapshot (generation stays
  stable); real changed state still republishes exactly once.
- **Fable bridge routes reach real Fable models.** `claude-bridge:claude-fable` now sends
  `claude-fable-5-1` to Claude Code. Before, the bridge sent the route text itself, which
  the native API rejected on every request. `claude-bridge:claude-fable-5-1` and
  `claude-bridge:claude-fable-5` send their own ids.
- **Invented Fable versions are removed from the picker.** `claude-bridge:claude-fable-4-8`,
  `-4-9`, `-5-0` and `-5-2` through `-5-5` never existed. They are rejected at selection,
  before any native process starts. A saved selection of one now fails early with
  "Unsupported Claude bridge model".
- **Fable keeps thinking on.** Reasoning `off` on a Fable route sends native effort `low`
  with adaptive thinking. Fable rejects disabled thinking, so Slo no longer offers an
  "off" that the model cannot honour.

### Verification and compatibility

- Add real converter/catalog/factory journeys over temporary state with the
  OpenRouter HTTP boundary mocked: fresh refresh persists a 64,000 budget,
  a stale 4,096 cache serves 64,000 without a refresh, an unreported route
  stays at 8,192 on the wire with an enforced ceiling of 8,192, and a
  persisted operator override still wins over the recomputed default.
- Non-OpenRouter providers are byte-identical through the cache merge; only
  the OpenRouter slice re-derives budgets. Malformed catalog metadata still
  fails closed and keeps the route ineligible.
- OpenRouter may reject a budget the account balance cannot cover with an
  HTTP 402; lowering `max_tokens` via an operator override always works.
  Durable schemas, model selection and packaging-owned launchers are
  unchanged; no cache migration is required.

### Changed

- Each bridge route maps to its native model id in one route table, and the SDK runtime
  sends that id without stripping a prefix. Grid and retained routes send the same ids
  as before. Direct catalog entries, including `claude-fable`, are unchanged.

## [0.31.4] — 2026-11-12

Changes since v0.31.3. Includes the Claude quota/session recovery fix from MR !165,
which was merged after the v0.31.3 tag and was not included in that release.

### Fixed

- **Claude quota limits are reported accurately.** Structured native rate-limit
  notifications and failed HTTP 429 results now produce usage-limit guidance,
  rather than a misleading malformed-response error or an instruction to start
  a new Slo session. Optional reset times are validated and displayed in UTC;
  missing or conflicting estimates are omitted.
- **Explicit continuation keeps the Slo conversation.** After native cleanup
  completes, a rejected invocation is retired without closing the host session.
  A later explicit prompt starts a fresh native conversation using retained Slo
  history. No automatic quota retry or provider fallback is introduced.
- **Completed work is preserved, not replayed.** Partial output and completed
  tool receipts remain in history. Reconstructing the conversation does not
  automatically resend old queries, tool results or file-changing actions.
- **Cancellation and delivery safety remain authoritative.** Ordered error
  notifications cannot overtake initialization or earlier response events.
  Native scope validation remains strict; cancellation, uncertain writes and
  failed cleanup take precedence over a reusable quota outcome, including
  cancellation during translator closure.

### Verification and compatibility

- Add real SDK/session/history journeys, mounted TUI recovery, composed
  child-to-parent failure reporting, cleanup/cancellation race tests and
  regression sensitivity checks.
- Verify a disposable installed wheel and managed child outside the checkout,
  including matching module provenance and rejection of checkout imports.
  Installed version assertions follow candidate metadata rather than a stale
  hard-coded release number.
- Durable history schemas, model selection and packaging-owned launchers are
  unchanged. This release requires no session migration.
- Tests use controlled native I/O; they do not establish live-provider account
  entitlement or unmodified CLI-auth behavior. Hosted publication and installer
  recovery are verified by the protected-tag release pipeline.

## [0.31.3] — 2026-11-12

Changes since v0.31.2.

### Fixed

- **One transcript block per tool call.** Blocks are keyed by the provider's
  opaque call ID and mounted only by a named start. Arguments, completion and
  results update that block; orphan updates and events after a result cannot
  create a second empty block. New prompts can reuse call IDs.
- **Single-source, close-once streaming.** The normalizer reads tool-call chunks
  when present, otherwise supported content blocks, and routes nameless argument
  fragments by their provider slot. It preserves IDs and argument pieces without
  inventing fallback calls. Completed messages and iteration-end confirmation
  close each call once while retaining the text/thinking safety net.
- **Late tool names keep watchdog timing correct.** Starts emitted from completed
  messages pause provider timing just like streamed starts; timing resumes after
  the last outstanding local tool result.
- **OAuth streaming names match bound tools.** The Claude Code Anthropic adapter
  normalizes decoded names on synchronous and asynchronous streaming paths before
  aggregation, consistently with non-streaming responses. Exact bound spelling
  wins, unique case-insensitive matches and existing aliases are supported, and
  ambiguous or unknown names remain unchanged. Streamed `Read` can execute the
  registered `read` and continue with its actual result.

### Verification and test infrastructure

- Add provider HTTP decoder, real graph/executor/display, official SDK bridge and
  filesystem-history journeys covering fragmented, parallel and empty-argument
  calls, result continuation, ordering and single-source agreement. Durable history
  format and exact-match tool execution are unchanged.
- Clear cached synthetic provider credentials between tests so negative managed
  launch tests cannot inherit keys captured by an earlier configuration reload.
- Retain primary FIFO journey errors alongside bounded writer-open diagnostics;
  cleanup failures without a primary error still fail. This is diagnostic coverage,
  not a claim that an intermittent FIFO failure's cause has been repaired.
- Scripted provider/SDK evidence is not live-provider or account certification.
  Hosted installer publication and release recovery gates remain tag-CI evidence.

## [0.31.2] — 2026-11-10

Changes since v0.31.1.

### Fixed

- **Claude response boundaries no longer interrupt tool recovery.** Text or
  thinking before a refused native tool now closes its native message without
  prematurely finishing the invocation. Claude can continue to a valid Slo tool
  or final answer without an unfinished-assembly error.
- **Safe transient connection recovery.** Connection failures proven to occur
  before submission can retry up to three total attempts after cleanup settles.
  Authentication, configuration, and uncertain query or tool-result delivery
  failures are not automatically replayed.
- **Progress survives failed turns.** Partial assistant text is retained for
  subsequent prompts without duplicating completed tool-round history.
- **Cancellation and cleanup remain authoritative.** Cancellation prevents retry
  successors, and failed cleanup retains its owner rather than starting another
  native invocation. Response ordering, tool execution, and usage accounting
  remain consistent across native message boundaries.

## [0.31.1] — 2026-11-08

Changes since v0.31.0.

### Fixed

- **Claude bridge runs survive refused native tool attempts.** When Claude
  requests a disabled built-in tool such as `Bash`, the native CLI owns its
  refusal. The bridge now continues reading instead of treating the tool name
  as a malformed response and terminating the run.
- **Only Slo-owned calls are published.** Mixed native/Slo batches and a native
  refusal followed by a Slo call preserve the normal Slo execution path without
  executing or recording the refused built-in as a Slo tool.
- **Protocol safety remains strict.** All native tool blocks are checked before
  filtering, including JSON arguments, finite values, call IDs, duplicate IDs,
  and assistant echoes. Malformed blocks still prevent call publication;
  non-Slo tools remain invalid inputs to `complete_call()`.

### Verification

- Add built-in-only and mixed-tool regression tests, echo validation and
  malformed-block safety cases.
- Add real-file, persisted-history journeys for refusal-to-answer,
  mixed-tool execution and refusal followed by a valid Slo tool call.
- Keep native CLI built-ins disabled and retain uncertain-submission safeguards.
  This release does not change the Claude Code system prompt or enable native tools.


## [0.30.3] — 2026-11-08

The first tag since v0.30.1. Version 0.30.2 was prepared but never tagged, so
this release also ships every 0.30.2 change listed below.

### Fixed

- **OpenRouter runs no longer fail after a reasoning + text + tool-call turn.**
  When a model streamed reasoning, visible text and parallel tool calls, the
  next request replayed the assistant message with `content: ["", "text"]`.
  OpenRouter rejects bare strings in a content list, so the run failed with
  "OpenRouter request failed. Retry later or check /auth." Outbound assistant
  content is now sent as typed `{"type": "text"}` parts, or `null` beside tool
  calls when no text remains. Tool calls and `reasoning_details` replay are
  unchanged; saved history was never affected (MR !157).
- **No duplicate abort settlement.** Continuation planning no longer raises a
  second cancellation when the completed attempt already reports `aborted`.
- **Rate preflight waits use the live `asyncio.sleep` again**, so injected
  recovery clocks cannot freeze an ordinary preflight wait.

### Changed

- **Bounded stream recovery owned by the session.** A recovery episode allows
  up to 30 extra reconnect submissions inside a 300-second admission window,
  with capped 1, 2, 4 … 64-second backoff. The continuation budget is 10 total
  submissions (the initial one plus up to nine continuations). Admission is
  rechecked after each wait; an admitted request is not time-limited.
  Committed tool history and unfinished visible text are preserved, and
  aborts during a wait cancel without another provider call.
- **OpenRouter is always eligible for continuation**, still behind the
  committed-output, `DO_NOT_REPLAY`, budget and abort safety gates.
- **`/model` suggestions are compact:** each entry shows
  `<model> (Ctx: <tokens>)`, or only the model name when the context window is
  unknown.
- **Specification and code-test-review skills** require full-feature
  overviews, typed interfaces, runnable vertical-slice tasks, test-first
  development and full-suite completion evidence.
- **Release evidence templates moved out of the repository**; README keeps the
  portable proof requirements. `SLO.md` now forbids implementation-tracking
  files under `docs/` or `implementation/` and new progress folders.

### Known limitations

- The recovery deadline uses Linux `BOOTTIME`, which counts time spent
  suspended. A long laptop sleep therefore uses up the recovery budget instead
  of pausing it.

## [0.30.2] — 2026-11-02

### Fixed

- Isolate per-workflow reconciliation conflicts so one inconsistent handle cannot block subsequent detached workflow launches. Retain conflicted snapshots and their capacity accounting, with safe diagnostic logging.
- Repair inferred failed or stalled workflow states from matching authoritative terminal status while preserving identity checks and terminal finality.
- Report orchestrator aborts as `workflow_aborted` through the inbox and TUI instead of presenting them as resumable failures.

### Changed

- Raise the default detached-workflow cap from 2 to 20, including the invalid-environment fallback; explicit overrides remain supported.

### Verification

- Add real-file regression journeys for launch recovery, conflict isolation, abort notification delivery, state identity/finality, and cap configuration.

## [0.30.1] — 2026-10-31

### Changed

- Authenticate GitLab release creation with the automatically supplied `CI_JOB_TOKEN`.
- Run CI through `make test PYTEST_WORKERS=6` (one worker per runner vCPU), retaining JUnit reporting and local worker defaults. Twelve workers oversubscribed the runner and was reverted before release.

### Fixed

- Isolate nested pytest collection from inherited CI options and update parallel-invocation assertions.
- Await admitted Herdr report settlement before lifecycle assertions and repair the child-supervisor test deadline handling.
- Preserve the isolated installer launcher and packaging-owned `slo-entry` contract.

## [0.31.0] — 2026-11-08

### Changed

- Enable Claude bridge routes by default in configuration for development and production. Set `SLO_CLAUDE_BRIDGE_ENABLED=0`, `false`, `no`, or `off` to disable explicitly; native authentication and release sign-off remain separate.

### Added

- Claude bridge steering through the shared queue, including fresh native restart after a parked tool round without duplicate tool execution.
- Typed orchestrator tools and Claude-backed children, including headless orchestrators and child authentication-failure reporting without fallback.
- History-off parity: each new prompt starts with empty host context and a fresh native session.

### Changed

- Model replacement retains orchestrator tools, prompts and pool in both directions.
- Rewrite the existing Claude bridge README section with current controls, shared-history behavior, offline verification boundaries and operator-only release limits.

### Verification

- Offline A1–A6/A18 cover steering, ordered admission, restart, failed cleanup, proven-unsent retry and abort; A7–A12 cover typed inventory, retained orchestration, scripted children and headless launch policy; A13–A16 cover reset/drain and history parity; A17 checks SDK pin and bundled CLI packaging without executing it.
- These checks do not establish live account/native compatibility or D1 release approval.

### Fixed

- **Launcher finalization no longer refuses real legacy console scripts.**
  `slo_is_recognized_generated_launcher`'s legacy (regex-based) template
  carried a spurious blank line between `from src.cli import main` and the
  `if __name__ == '__main__':` guard that pip's distlib script template never
  emits, so `install.sh --finalize-launcher` (and therefore `slo update
  --development`) failed with "entry launcher is not the expected generated
  src.cli trampoline" on any venv whose console scripts were written by the
  older template. The template and every test fixture now match the real
  generated bytes exactly.

### Changed

- **Specification skills split into overview, sub-specs and family review.**
  `feature-specifications` now writes only `overview.md` (domains, journeys,
  interfaces, duplicate-code table, open decisions, delivery order).
  `breakdown-feature-spec-to-tasks` expands it into standalone engineering
  sub-specs (`<NN>.a.n-<slice>.md`) and `task-list.md` instead of publishing
  JIRA sub-tasks. `feature-specification-verification` reviews the whole family
  once and routes REVISE findings to the skill that owns the failing document.
  All three require a blocking duplicate-code check, keep cohesive steps (a
  write and its flush) in one method, list convention skills per language, and
  put end-to-end behaviour tests first, with unit tests only for complex
  computation. The `specification-development` workflow, orchestrator routing,
  `gather-feature-context`, `feature-specification-with-html` and the
  orientation guides follow the new order.

### Removed

- **`feature-specifications-pre-hook` and `feature-specifications-post-hook`.**
  The overview author's own checklist and the family review replace them.

## [0.30.0] — 2026-10-30

### Changed

- Correct the requested release numbering to v0.30.0 with matching package
  metadata. Existing v0.3.0 and v0.3.1 tags remain immutable; v0.30.0 sorts
  above v0.22.0 for plain `slo update` selection.

### Fixed

- Provision Linux release CI pipx in a pinned, tool-owned virtual environment
  so recovery and hosted smoke tests can change HOME without losing its module.
  Linux acceptance gates remain mandatory; the existing macOS exclusion is unchanged.

- Support pipx 1.0's authoritative `list` venv-root header when the modern
  environment query is unavailable, without guessing a filesystem layout.
- Recognize the exact observed modern pip/uv console-script bodies and validated
  Python `-E` shebangs; retain fail-closed rejection of modified launchers.

### Preserved

- Retain the v0.3.1 header simplification and v0.3.0 Finder, `/code` and
  double-Escape behavior. Keep the updater, packaging-owned `slo-entry`, Python
  `-I` wrapper, containment validation and atomic launcher replacement contracts.
  Installer compatibility changes above do not weaken these security boundaries.

## [0.3.1] — 2026-10-30

### Fixed

- Keep the main TUI header to `slo · <working directory> · session <session_id>`
  and the existing status indicator. Use the selected session's working directory
  and full ID, retain home-directory abbreviation, and omit model, reasoning,
  authentication and session-name metadata from the header only.
- Include the Linux release CI repairs merged after v0.3.0: install dependencies
  directly in the verified Python 3.11 image without activating a disabled Poetry
  virtualenv, and explicitly install Debian's `docker-cli` for the dind matrix.
  Only the operator-waived macOS gate is excluded; Linux pipx recovery, all four
  Docker installer images and hosted installer verification remain release-fatal.

### Preserved

- Keep the packaging-owned `slo-entry` trampoline, isolated `slo` wrapper,
  installer validation and recovery contracts unchanged.
- Retain the v0.3.0 dirs-first Finder with literal separators, safe `/code`
  file/directory arguments and session authority, and double-Escape abort/reset.

## [0.3.0] — 2026-10-29

### Fixed

- **Finder path suggestions use compact, directories-first rows.** Directory
  labels end in `/`; file labels do not. Each path occupies one display line
  without a redundant file/directory description. Display escaping covers unusual
  line separators without changing the literal path inserted into the prompt.
  Quoted directory navigation, cursor placement, surrounding text and undo/redo
  preserve exact filename characters through the local prompt document adapter.
  Non-path slash-command descriptions remain available.
- **`/code` accepts existing directories as well as files.** Paths resolve against
  the selected session's working directory and retain that session's terminal
  authority. The launcher submits `nvim -- <absolute-target>` as literal arguments,
  never shell-evaluated text. Missing paths, malformed input, NULs, broken links
  and unsupported filesystem objects are refused before terminal submission;
  cancellation and session replacement retain their existing cleanup behavior.
- **Two consecutive prompt-focused Escapes abort the active run.** A second
  Escape within 0.5 seconds uses the actual `/abort` flow and persisted cancellation
  lifecycle. The first Escape still dismisses suggestions. Intervening keys,
  edits, cursor/selection changes, focus/modal changes, commands and session/run
  transitions reset the sequence so stale input cannot trigger an abort.

### Verification and limitations

- Accepted feature snapshot: full default non-E2E suite **11,178 passed**, with
  **19 unchanged policy deselections**; independent affected review **168 passed**
  and completion checks **81 passed**. Scoped Black and mypy checks passed for
  all 11 changed/new Python files. Release metadata guards are checked separately
  after the version change; exact-head CI must pass before merge.
- The prompt document adapter is verified with Textual 8.2.8; dependency upgrades
  must retain literal-path editing and history regressions. Recording terminal
  tests prove safe argv/session authority, not a real nvim launch or readiness.
- The pending header change is **not included** in this release.
- Version **0.3.0 is intentional**, despite the existing higher numeric v0.22.0
  tag. Plain `slo update` continues to select the highest numeric release,
  v0.22.0; publishing the installer pinned to v0.3.0 does not change that policy.

## [0.22.0] — 2026-10-18

**Orchestrated workflows gain reasoning-level control and honest budget
accounting, every managed agent launch is import-isolated like the installed
wrapper, and the prompt input trades its rounded box for two horizontal accent
rules.**

All changes since v0.21.2 are six non-merge commits:
[compare v0.21.2...v0.22.0](https://gitlab.com/core-27/slo/-/compare/v0.21.2...v0.22.0).

### Added

- **Reasoning levels in managed workflow launches** (`a37eaf3`). The
  `launch_workflow` tool accepts an optional canonical `reasoning_level`
  (`off`/`minimal`/`low`/`medium`/`high`/`xhigh`/`max`) alongside `brief`,
  `cwd`, and `model`. The schema now rejects unknown fields
  (`extra="forbid"`), and an invalid canonical literal returns a safe
  validation-error JSON instead of a traceback. The detached orchestrator
  receives the resolved level as a single optional `--reasoning` CLI argument
  (`src/agents/slo_agent/orchestrator/launch_tool.py`,
  `src/cli/typer_dispatch.py`). Resolution is inference-only and explicit
  override wins: a call-level value beats the tool's immutable bootstrap-time
  snapshot (`session.active_reasoning_level` bound once by
  `OrchestratorSessionBootstrap.attach`); a null snapshot omits the flag so the
  child's own preference/seed resolution applies — later `/reasoning` changes
  do not retroactively alter a running workflow. Clamping stays in the existing
  child model-policy owners; the launcher records the *requested* level and
  never claims an *effective* one, and a launch acknowledgement proves spawn
  only, not child admission. Managed `/workflows resume` does not retain the
  initial override; resumed configuration follows normal resume/preferences
  policy. Unsupported audit values (aliases such as "extra-high") are rejected
  at the schema boundary rather than forwarded.
- **Higher orchestrator budget defaults with an explicit user-override
  contract** (`fab7f1d`). The prompt-level defaults in the orchestrator system
  prompt (`spawn_tool.py`) rise from 8 workflow turns per task and 6 dispatch
  calls per turn to **60 turns and 20 dispatches** (derived ceiling 1,200
  calls, not a separate tracked limit). Explicit user instructions may raise,
  lower, or remove either budget — including unlimited — and win over defaults
  and workflow-specific numbers; effective limits are recorded before starting,
  carried into phase prompts and continuations, and changing a budget never
  resets consumed counts. Overrides do **not** loosen runtime caps
  (`SLO_SUBAGENT_MAX_CONCURRENCY=6`, `SLO_SUBAGENT_MAX_TASKS=8`,
  `MAX_DETACHED_WORKFLOWS=2`), the 3-retries / never-retry-abort policy,
  required independent review, or cancellation handling; remaining constraints
  are disclosed, not bypassed.
- **Horizontal accent rules around the prompt input** (`db26b71`, spec 94
  ticket T01). `PromptInput` is now framed by two solid `$accent` rules (top
  and bottom) with no side edges or rounded corners, replacing the previous
  `border: round $accent` rectangle (`src/tui/app.tcss`). The rule applies to
  both `PromptInput` and `PromptInput:focus`, so focus can no longer fall back
  to Textual's default focus border. Mounted-TUI tests
  (`tests/tui/test_prompt_input_rules.py`) read painted compositor cells to
  prove the rules, the absence of side edges, focus-state parity, and that
  prompt text never lands on a rule row.

### Fixed

- **Phantom dispatch-limit stops** (`d384c49`). A child sub-agent claimed a
  nonexistent "four dispatches total" cap and the orchestrator accepted it
  unverified, presented it as a harness restriction, and stopped a workflow
  with ample budget left. The orchestrator prompt and the shared workflow
  skill now state explicitly that turns and per-turn dispatches are the only
  two prompt-level budgets — there is no task-wide dispatch cap, no total
  child-task cap, and no per-phase dispatch cap — that retries, REVISE loops,
  review, and synthesis dispatches all draw from the same per-turn budget, and
  that 1,200 is a derived arithmetic ceiling (turns × per-turn budget), not a
  limit to track. Orchestrators must verify any sub-agent limit claim against
  the prompt and installed skills before acting on it and never treat an
  unsupported claim as a reason to stop.
- **All managed agent launches run in Python isolated mode** (`2eca91f`).
  Sub-agents, detached workflows, and resumed workflows now spawn with
  `sys.executable -I -m src.cli` (`orchestrator/process.py`,
  `orchestrator/launch_tool.py`, `orchestrator/relaunch.py`), matching the
  installed wrapper from v0.20.0. A hostile project `PYTHONPATH`, `PYTHONHOME`,
  or working-directory package can no longer control the agent's own imports;
  the child-environment allowlist, session identity, reasoning flags, and
  timeout forwarding are unchanged, and project subprocesses launched by agent
  tools keep their own explicitly configured import environment. Regression
  tests (`test_launch_isolation.py`) prove isolation behaviorally.
  **Requirement:** Slo must be installed (editable installs supported) in the
  interpreter that launches managed agents — a bare source checkout on cwd or
  `PYTHONPATH` is no longer sufficient for `-I` launches (`docs/INSTALL.md`).

### Changed

- **Orchestration skills relocated to their own group** (`55e78ca`, spec 95).
  Six orchestration resources (`orchestrator`, `headless-orchestration`,
  `workflows`, and the three workflow files `code-test-review.md`,
  `gitlab-code-test-review.md`, `specification-development.md`) moved from
  `skills/design-and-analysis/` to `skills/orchestration/`. Skill names and the
  bundled → user-skill → user-workflow override precedence are unchanged; the
  registry (`src/agents/skills/registry.py`) gained an `Orchestration` group
  between Design-and-Analysis and Coding, and `skills/INDEX.md`, runtime prompt
  paths, and wheel-content expectations were updated. Old
  `skills/design-and-analysis/` paths no longer exist — update any external
  references.
- **Headless-orchestration guidance made explicit about reasoning**
  (`55e78ca`). The skill now separates the managed orchestrator's own
  `reasoning_level` from per-child `reasoning_level` task fields (the task key
  is `reasoning_level`, not `reasoning`; the orchestrator never forwards its
  own reasoning to children), uses native `tasks` arrays with canonical
  lowercase values, documents model-policy clamping semantics (requested vs
  effective recorded separately), exposes schema/version/resume limits
  (`/workflows resume` forwards neither model nor reasoning overrides), and
  keeps the `/workflows abort`-never-`pkill` stop contract.
- **Evidence-gated workflow progression replaces confirmation-mode selection**
  (`55e78ca`). The named workflows now advance only on verified phase artifacts
  and verdicts with required independent review and completion checks; process
  completion or a clean exit alone is not acceptance. External-action authority
  (commit/push/merge) is unchanged — shipping guidance grants no implicit
  commit, push, or merge.
- **Context-gathering and design guidance generalized** (`55e78ca`).
  `gather-feature-context` is now language-aware for Python, Go, and TypeScript
  with framework-neutral tracing, source-availability checks, verified schemas,
  and evidence-backed behavior maps. `solution-design` requires domain-first
  contracts, complete vertical journeys (interfaces, migrations, layered
  verification) rather than horizontal slices.

### Migration notes

- **No data, history, credential, or config migration is required.** No
  persistence layout changed; existing sessions, handles, and stores are
  untouched.
- **`launch_workflow` callers:** an invalid `reasoning_level` or unknown field
  now returns a validation-error JSON instead of being silently accepted; use
  canonical lowercase literals (`off` … `max`), not aliases.
- **Managed launch isolation:** a running session's managed children must find
  Slo importable in the parent interpreter independent of cwd/`PYTHONPATH`.
  Development checkouts need an editable install (`poetry install`), not just a
  source directory.
- **Skill paths:** external tooling or docs referencing
  `skills/design-and-analysis/{orchestrator,headless-orchestration,workflows}/`
  must be updated to `skills/orchestration/`.

## [0.21.2] — 2026-10-13

### Added

- GitHub outage fallback for the pipx installer and `slo update`. GitLab remains
  primary; an inaccessible primary permits one retry from `slostack/slo` with the
  same ref and package subdirectory. Latest-release tag lookup also falls back.
  Reachable-primary build/dependency failures are not retried. Custom repository
  URLs require an explicit mirror; `SLO_REPO_FALLBACK_URL=''` disables fallback.
  Anonymous installs require a public mirror; setup tokens are never embedded.

### Fixed

- Release-preparation validation checks the current package version against the
  changelog instead of hard-coding the previous release candidate.

### Changed

- Include the merged skills reorganization from main.

## [0.21.1] — Unreleased

Local release candidate only: static gates remain unwaived, independent review
and completion assessment are pending. No tag, release or deployment is claimed.

### Added

- `gpt-6-luna`, `gpt-6-sol` and `gpt-6.1-sol` support both OpenAI Platform
  API keys and the existing ChatGPT subscription OAuth lane. Default reasoning
  is medium; Luna/Sol off sends none, while 6.1 Sol off retains required low
  effort. The default model remains gpt-5.4.
- `openrouter:typesafe/jev-router` uses authenticated OpenRouter discovery, not
  a static seed or OpenAI credentials. Unknown output limits retain the local
  conservative cap; unknown reasoning controls mean provider default, not off.
  Refresh previously ineligible cached rows with `/model refresh`.

### Changed

- All CI runnable jobs require both `mgr-01` and `shared` runner tags; macOS
  retains its additional `macos` requirement. Docker privileged-service and
  release dependency gates are unchanged. Runner availability must be verified
  before release; tags alone do not prove execution capability.

### Fixed

- Pin request policy and transport to the captured model/auth lane. Platform
  Responses option validation and sampling/cap sanitation do not overwrite
  subscription headers, instructions adaptation or output-cap removal.
- Keep selection, startup, reasoning and picker presentation on the session
  snapshot; validate eligibility before adoption and lazy credential refresh.
- Preserve seed-owned policy flags in memory while excluding them at the
  schema-2 cache writer boundary. Frozen readers and ordered history replay
  retain their existing persistence contracts.

### Verification boundary

- SDK, tool/resume, mixed-lane and compatibility evidence is offline synthetic,
  not live entitlement, subscription availability or paid-inference evidence.
  Current local preparation gates are recorded in
  `docs/implementation/89-gpt-6-support/release-prep-dispatch3-20261010.md`.

### Fixed

- Mixed-version state compatibility: provider catalog data now uses
  `model_catalog_cache.v2.json` / `model_catalog_cache.v2.lock`; OpenRouter
  credentials use `authentication.additional-providers.json`. Released files
  retain their compatible shapes. **No action needed for released users.**
- Unknown saved direct models resume with full history on the preferred/default
  model and show a startup notice. Offline tests run real `v0.20.1` source to
  verify rollback and alternating continuation. Pre-fix development builds only
  require the manual cleanup documented in README; no automatic cleanup occurs.

## [0.20.1] — 2026-09-29

**Compaction now uses provider-correct summary requests, warns before very
large histories become slow, records safe failures durably, and shows live
progress during manual compaction.**

### Added

- **A 256k-token compaction latency advisory.** At context-window refresh
  boundaries, an available estimate at or above
  `SLO_COMPACTION_ADVISORY_TOKENS` (default `256000`) emits one visible prompt
  to run `/compact`. The advisory is in-memory, re-arms only after the estimate
  falls below the threshold, and never compacts automatically. The existing
  automatic trigger remains 70% of the effective model context window.
- **Live `/compact` activity feedback.** Long-running slash commands can declare
  `shows_activity`; `/compact` uses the existing fixed `ThinkingSpinner`, which
  displays `Compacting session history…` while the summary request runs and is
  always removed after dispatch.

### Fixed

- **ChatGPT subscription compaction requests use the correct wire shape.** The
  single compaction summary seam now applies the existing ChatGPT backend
  adapter for direct OAuth models: system content is hoisted into top-level
  `instructions`, and unsupported `max_tokens`, `max_output_tokens`, and
  `max_completion_tokens` fields are omitted. OpenAI API-key, Anthropic, and
  Kimi direct requests retain their previous shape.
- **Model-pool compaction fallback preserves each destination lane's contract.**
  Pool summaries pass the raw system/user message pair and reserved output cap
  through the pool so every selected or fallback member applies its own
  request adapter. Codex-to-non-Codex fallback restores system messages and the
  cap; non-Codex-to-Codex fallback produces instructions without output-token
  fields.
- **Compaction failures are durable and secret-safe.** Manual and forced
  overflow failures emit bounded redacted `compaction_failed` events and append
  one existing-kind `run_failed` audit record with safe provider/status
  metadata. Failure records remain excluded from replay context, and
  persistence failures log only safe exception classes.

### Changed

- **Manual, automatic, and overflow compaction share one summary invocation
  seam.** Provider adaptation, model-pool routing, and the reserved output
  budget now have one owner, reducing divergent behavior between compaction
  entry points without changing the 70% automatic threshold.

### Verification

- Full non-E2E suite: **4,316 passed, 15 deselected** under the 6 GiB process
  memory cap.
- Added offline wire-contract, pool-fallback, advisory one-shot/re-arm,
  redaction, durable-history, replay, and Textual loader coverage.
- Changed Python files pass Black. Targeted mypy reports only the existing
  `TranscriptProjector` optional `tool_name` mismatch already present on
  v0.20.0; this release introduces no new mypy finding.

## [0.20.0] — 2026-09-28

**Installed Slo now starts in Python isolated mode so a target project's
`PYTHONPATH` cannot replace Slo's own runtime imports.**

### Added

- **Packaging-owned `slo-entry` trampoline.** The public `slo` command is a
  portable POSIX wrapper invoking the validated pipx interpreter with `-I` and
  the separate entry script. Ordinary environment settings and credentials
  remain available; isolated mode changes Python import resolution, not
  `os.environ`.
- **Cross-platform regression and release coverage.** Tests cover hostile
  working directories/import paths, launcher refusal and failure preservation,
  updater ordering, scheduler execution, and Linux/macOS release contracts.

### Fixed

- **Current generated console scripts are recognized.** Finalization accepts
  both the older regex-based console script and the current minimal script
  using `sys.argv[0].removesuffix('.exe')`. Recognition compares complete known
  bodies without executing them; foreign imports, extra code, and incorrect
  interpreter paths are rejected. This repairs the observed 0.20.0-development
  failure: `entry launcher is not the expected generated src.cli trampoline`.
- **No BusyBox dependency in updater test fixtures.** Tests use available
  standard tools instead of assuming `/usr/bin/busybox` exists.

- **Isolated pipx launcher finalization is fail-closed.** The generated public
  `slo` launcher delegates only through packaging-owned `slo-entry`; finalization
  validates the pipx venv and staged file at each filesystem boundary, uses an
  atomic replacement, and refuses unsafe, altered, or user-owned launcher
  artifacts. A normal `<venv>/bin/python` link may resolve to its base
  interpreter only after executing that venv-side path proves `sys.prefix`
  exactly equals the validated pipx venv. Outer-venv links, malformed or cyclic
  interpreter chains, and unsafe launchers remain refused.

### Changed

- **Supported updates finalize the launcher after reinstalling.** The packaged
  installer remains the sole wrapper writer. `slo update` runs its launcher
  finalizer before conditional shell-default finalization. Direct pipx
  install/upgrade/reinstall commands bypass this step; use the matching public
  installer to restore the wrapper. Downgrading to a pre-isolation release
  restores that release's plain launcher and loses isolation.
- **Launch consumers have explicit boundaries.** Scheduled installed commands
  use the wrapper; headless children retain their sanitized environment policy,
  rather than inheriting `-I`. The visualizer no longer forwards `PYTHONPATH`
  into its trusted source-checkout fallback. Target `.envrc` files are untouched.
- **The GitLab release contract is test-gated.** A tagged pipeline runs the
  non-E2E tests before publication. Formatting and lint remain local developer
  checks, not CI gates. After publication,
  GitLab requires direct pipx recovery, hosted installer, macOS, and the
  Ubuntu 22.04/24.04 plus Debian 12/13 Docker installer matrix before its
  release-record job can run. This repository only parses and collects these
  contracts locally; it does not claim external Docker, hosted, macOS, or CI
  evidence.

- **`make release` only creates and pushes the tag.** GitLab remains the sole
  release authority, and the deployment helper applies strict SemVer tag
  validation, including valid prereleases.

- **`find` and `grep` search nested directories for file-name globs.** A
  pattern with no `/` (for example `*.py`, `process.py`) matched only the
  search directory's direct children, so agents got "no files matching" /
  "no matches" for files one level down and concluded they did not exist.
  Such patterns now match at any depth, like `find -name` and `rg -g`; a
  pattern with a `/` (`src/*.py`, `**/*.json`) is matched relative to the
  search directory as before. The rule lives in one place,
  `src/agents/tools/_glob.py`.

## [0.19.0] — 2026-09-26

**`slo update` now sets missing Slo environment defaults, and the system prompt
tells the agent where skills and the knowledge base came from and how to find
them when that path is wrong.**

### Changed

- **`slo update` sets missing environment defaults.** After a successful pipx
  reinstall, every mode (`slo update`, `--development`, `--ref`) checks for
  `SLO_HOME`, `SLO_SKILLS_DIR`, and `SLO_KB_DIR` (or `KB_DIR`). When any is
  missing it runs the installed `install.sh --finalize-environment`; variables
  that exist are never changed. It warns when an existing `SLO_SKILLS_DIR` has
  no `INDEX.md` or differs from the skills just installed. This supersedes
  spec 80.a.2, where `slo update` never wrote shell state; `install.sh` remains
  the only writer and now ships inside the package.
- **Managed environment defaults `SLO_KB_DIR`.** `~/.slo/shell/environment.sh`
  sets `SLO_KB_DIR` to `$KB_DIR`, else `$SLO_HOME/KnowledgeBase/KB`, only when
  it is unset. Only the variable is set; the directory is never created.
- **System prompt names its sources.** The Skills section shows the resolved
  `INDEX.md` path, the setting it came from, and OS-independent recovery steps
  (`$SLO_SKILLS_DIR` → `$SLO_HOME/skills` → `pipx runpip slo show slo`). The
  Knowledge Base section shows the resolved path and source, the lookup order
  (`SLO_KB_DIR` → `KB_DIR` → `$SLO_HOME/KnowledgeBase/KB`), and that a missing
  knowledge base never blocks a task.
- **`SLO_HOME` is honoured for the skills fallback.** The second skills
  candidate is `$SLO_HOME/skills`, not a hard-coded `~/.slo/skills`.
- **A knowledge-base path that points at a file** (for example
  `.../KB/Welcome.md`) now resolves to its directory, in both the runtime and
  the `locate-knowledge-base` skill, which also accepts `KB_DIR`.

## [0.18.1] — 2026-09-26

**Skills no longer stop when no knowledge base is configured.**

### Changed

- **Non-blocking knowledge-base discovery.** A new `locate-knowledge-base`
  skill checks `SLO_KB_DIR`, then `$SLO_HOME/KnowledgeBase/KB`
  (`~/.slo/KnowledgeBase/KB` by default), for a `Welcome.md` or `index.md`
  entry point. When none is found it tells the user, offers to create one,
  sets `SLO_HOME` if unset, and keeps working. The specification workflow no
  longer treats reading `$SLO_KB_DIR/Welcome.md` as a pre-condition, and every
  skill that reads the KB now defers to this procedure. A committed-skills
  test enforces it.

## [0.18.0] — 2026-09-26

**The TUI now renders assistant and user messages as selectable Markdown with
aligned tables, the public installer persists Slo home and vendored skills
defaults, and the skill library gains MR/PR review, implementation-detail, and
workflow-abort guidance.**

### Added

- **Selectable Markdown transcripts.** Assistant messages render as
  Markdown while their visible content stays selectable (`38d5528`).
- **Aligned Markdown tables.** Tables render as aligned terminal columns
  using display-cell widths, keeping raw Markdown, selection, and inline
  styles. Fenced-code lexer aliases now cover Go, C/C++, C#, Java, Rust, and
  Zig (`c117afe`).
- **Installer persists Slo home and vendored skills defaults.** The pipx
  install resolves the installed distribution, validates its
  `skills/INDEX.md` tree, and atomically writes the Slo shell environment
  file, with idempotent source blocks for Bash, Zsh, and POSIX login
  profiles. Explicit environment overrides are preserved and unsafe
  user-managed files are refused (`c79ba40`).

### Changed

- **User-message cards regain vertical spacing** after the Content
  rendering migration: compact turns match tool-call height, fill the
  transcript width, and grow with multi-line text (`c117afe`).

### Skills and documentation

- **MR/PR review guidance.** `development-reviews` is now a guided,
  severity-ranked review workflow, and `code-review-rules` covers domain
  ownership, directory queries, migrations, and review output (`e42561a`).
- **Implementation-details granularity sample.** A shipped `skills/samples`
  reference shows code-level feature-spec examples. Specification
  verification treats ambiguous implementation detail as CRITICAL
  (`72015b3`).
- **Stop detached workflows with `/workflows abort`, never `pkill`.** A
  raw kill leaves a stale workflow handle that makes every later
  `launch_workflow` in the session fail with `no evidence-backed
  correction`. Documented in `headless-orchestration`, and repeated in
  `orchestrator` and `code-test-review` (`218203a`).

### Tests

- Headless workflow launch routing clears an inherited `SLO_WORKFLOW_ID`,
  so the routing end-to-end test is deterministic when run from inside a
  detached workflow (`6070de6`).
- The committed skills catalog expectation recognises the `samples` group
  (`7e9b086`).

## [0.17.0] — 2026-09-16

**Kimi K3 reasoning is now correctly catalogued and wired: Slo maps its
canonical reasoning levels to K3's native top-level ``reasoning_effort``
field, verified against the live Kimi For Coding lane.**

### Fixed

- **K3 reasoning was not exposed to operators.** The model catalog now
  carries a K3-only reasoning profile with canonical levels ``low``,
  ``high`` and ``xhigh`` — ``xhigh`` is the K3 default and maps to Kimi's
  native ``reasoning_effort=max``. K2 models remain reasoning-off only.
- **Unknown-Kimi compatibility no longer swallows real errors.** The
  conservative fallback for unknown ``kimi-*`` identifiers applies only
  when the model is absent from the catalog; resolution failures for
  known catalogued Kimi models propagate instead of being silently
  absorbed.

### Verified

- **Live coding-lane feasibility gate (2026-09-16).** Three minimal,
  body-discarding authenticated requests to
  ``https://api.kimi.com/coding/v1/chat/completions`` with
  ``reasoning_effort=low``, ``high`` and ``max`` all returned HTTP 200
  for ``kimi-k3``, confirming the native field on Slo's subscription
  lane. No credential, header, or response body was retained.


## [0.16.5] — 2026-09-14

**Subscription sign-in now shows its instructions: the OpenAI device code and
verification URL render, and every authorization URL is a clickable link.**

### Fixed

- **The authentication modal never showed any OAuth instructions.**
  `AuthenticationScreen` defaulted its factory to the `OAuthFlowFactory`
  *class*, not an instance. Calling it with keyword arguments raised
  `TypeError` inside a fire-and-forget `asyncio` task, so every browser
  and device attempt stayed on "Preparing sign-in instructions…" with
  no URL, no code and no error. The factory now exposes `__call__`
  (delegating to `for_provider`), the screen defaults to
  `OAuthFlowFactory()`, and the start task has a done-callback that
  paints a safe error and discards the response channel on failure.
- **OpenAI device authorization rejected the live payload.** OpenAI's
  `deviceauth/usercode` endpoint returns `interval` as text (`"5"`,
  confirmed against the live endpoint on 2026-09-14). The provider
  accepted only `int` and raised a protocol error before presenting the
  verification URL and user code. It now accepts an int or trimmed
  decimal text, and rejects bool, negative, float, non-decimal, null and
  missing values. Device endpoints are provider properties, so tests
  serve a live-shaped payload from a local HTTP server instead of
  monkeypatching.
- **Start failures are visible.** A failed device start paints its safe
  error inside the modal at 80×24 instead of disappearing.
- **Opening a browser can no longer freeze the TUI.** `webbrowser.open`
  ran synchronously on the event loop; on a Linux host without a
  graphical session it can start a console browser that takes over the
  terminal. The new `BrowserHost` skips opening on headless hosts
  (only `darwin`/`win32` or a set `DISPLAY`/`WAYLAND_DISPLAY`/`BROWSER`
  count as graphical). Elsewhere the open runs concurrently off the loop,
  so it never holds back a pasted authorization response.

### Added

- **Clickable authorization links.** A single `AuthorizationLink` widget
  (a thin subclass of Textual's `Link`) renders the browser authorization
  URL for every browser-capable provider (Anthropic, OpenAI) and the
  device verification URL. The painted text carries an OSC 8 hyperlink,
  so terminals can Cmd/Ctrl-click it even over SSH. Click or Enter calls
  `SloTUI.open_url` on a best-effort basis. The URL still wraps at 80
  columns, stays selectable and markup-safe, and is never logged. The
  loopback redirect URI stays plain text.
- **Painted-output regression tests.** The E2E tests drive the real
  screen → factory → flow → provider stack and assert what the compositor
  painted (text and link targets), not widget state. Against the pre-fix
  commit they fail. An opt-in `@pytest.mark.e2e` live smoke paints real
  OpenAI device instructions and cancels before approval.

## [0.16.4] — 2026-09-11

**Fixed a blank green tool block flashing into the transcript before a tool call streamed any arguments.**

### Fixed

- **Empty `tool_call_delta` events no longer mount a blank `ToolExecutionBlock`.**
  The assistant-chunk normalizer can emit a `tool_call_delta` that carries
  neither argument JSON nor parsed input — the provider's tool-call
  announcement chunk. `TranscriptProjector` called `_ensure_tool_block`
  unconditionally on every delta, so that announcement mounted a green
  tool-execution block with an empty headline moments before the real
  arguments arrived. The delta branch now mirrors the existing content
  guards on `thinking_delta` / `text_delta` / `tool_call_start`: a delta
  with no `tool_arguments_delta` and no `tool_input` is dropped, and the
  block first appears when real tool data arrives (a contentful delta or
  `tool_call_end`), fully formed. Non-streaming providers that send one
  shot of pre-parsed `tool_input` still mount immediately.

### Added

- **Plugin extensions with streaming tool output (spec 75).** Plugins can
  ship their own tools, widgets, and renderers; streaming-capable tools
  publish in-progress output snapshots to the live tool block.
- **Bundled plugins now ship inside the wheel** — a packaging fix so a
  `pipx install` carries the plugin tree instead of an empty directory.

### Removed

- **Mermaid chart cards (spec 77) reverted.** The fence-rendering feature
  landed on `main` and was backed out in the same window; `main` carries
  neither the feature nor a behaviour change from it.

### Fixed (release tooling)

- **`publish-installer` points at `slo/install.sh`** — the monorepo layout
  moved the installer into the `slo/` package directory and the publish
  job still fetched the old root path.

### Tests

- Regression test: an announcement-only `tool_call_delta` mounts nothing,
  writes nothing, and records nothing; the following `tool_call_end`
  mounts exactly one block with the full parsed input.
- Plugin renderer overrides no longer leak between tests.

## [0.16.3] — 2026-09-06

**Fixed a broken install: `slo` crashed on startup on every clean machine.**

### Fixed

- **`ModuleNotFoundError: No module named 'click'` on a fresh `pipx install`.**
  `src/cli/app.py` imported `click` directly while never declaring it as a
  dependency — it arrived transitively via `typer`. Typer 0.20 vendored Click as
  `typer._click` and dropped the `click` distribution, so a clean install got no
  `click` at all and every `slo` invocation died on import. The import is gone;
  the group context is now annotated `typer.Context`, which is the class Typer
  actually passes. Declaring `click` would have been wrong — it installs a
  *different* Click than the one Typer uses.
  Dev machines were unaffected because the dev-group `black` pulls `click` in.

### Changed

- **Declared five dependencies that were only reaching the wheel transitively** —
  `pyyaml`, `rich`, `anthropic`, `openai`, and `httpcore` are all imported
  directly by shipped code.
- **Narrowed `typer` to `>=0.26,<0.28`.** `pipx` resolves from `[project]
  dependencies`, never from `poetry.lock`, so the previous `>=0.12,<1.0` range
  shipped users a Typer the suite had never exercised — that gap is what let the
  vendored-Click change through.

### Verification

- Added `tests/cli/test_declared_dependencies.py`: an AST walk over `src/` and
  `config/` asserting every third-party import is declared, plus a guard that no
  shipped module imports `click`. It runs in the default suite — the existing
  installer smoke test carries the `e2e` marker that CI's `-m 'not e2e'`
  deselects, which is why this reached a release.
- Confirmed end to end with a clean `pipx install` in a `debian:12` container
  (Python 3.11, Typer 0.27.2, no `click` present): `slo --version`, `slo --help`,
  `slo schedule list`, and `slo run --help` all succeed, and importing every
  module under `src` reports nothing missing.

## [0.16.2] — 2026-09-04

**Expanded TUI transcript retention.**

### Changed

- Increased `TRANSCRIPT_WINDOW_SIZE` from 80 to 500, retaining up to 500 mounted
  transcript children before history-backed eviction begins.

### Verification

- Added a regression assertion that pins the production transcript window at 500.



## [0.16.1] — 2026-09-04

**Reliable provider-progress timing around local tool execution.**

### Added

- **`WatchDogTimer`** — a per-stream provider-progress watchdog that owns the
  first-progress/idle deadline state and tracks local tool calls through their
  completed results.

### Fixed

- **Slow local tools no longer look like stalled provider streams.** A tool-call
  stream can emit an empty assistant closure chunk before LangGraph returns the
  tool result. Previously that chunk could re-arm the provider idle timer while
  local work was still in flight, causing an erroneous provider timeout and
  recovery attempt. Provider timing now remains suspended until every observed
  `tool_result` balances its `tool_call_start`.

### Changed

- The default provider first-progress and idle deadlines are both now **300
  seconds** (previously 90 and 120 seconds), reducing false stall detection for
  valid slow-to-start or sparse streams. Operators can override either value
  with `SLO_PROVIDER_STREAM_FIRST_PROGRESS_TIMEOUT_SECONDS` and
  `SLO_PROVIDER_STREAM_IDLE_TIMEOUT_SECONDS`.
- The default `bash` tool timeout is now **1,800 seconds (30 minutes)**
  (previously 600 seconds). `SLO_BASH_DEFAULT_TIMEOUT_SECONDS` continues to
  override that fallback; an explicit tool-call timeout still takes precedence,
  and `0` disables the default ceiling.
- Headless, orchestration, README, and knowledge-base documentation now
  distinguish provider-read deadlines from independently bounded local tool
  execution.

### Verification

- Full non-E2E suite: **3,615 passed, 6 deselected**.
- Added watchdog unit coverage for first-progress and idle failures, stream
  completion, non-timeout propagation, and multiple in-flight tools, plus the
  graph-level delayed-tool-result regression.


## [0.16.0] — 2026-09-04

**Resilient detached workflows and evolved TUI experience.**

### Added

- **Durable detached-workflow supervision (spec 71).** Orchestrator, fleet,
  abort-request, and child terminal-status records are now persisted atomically.
  The TUI can reconcile lifecycle state, show fleet and cleanup diagnostics, and
  resume stalled or failed workflows in place with `/workflows resume <workflow-id>`.
- Advisory headless heartbeat telemetry, watchdog diagnostics, incremental
  visualizer capture tails, process liveness probing, and safe relaunch support.
- TUI transcript improvements: dedicated thinking blocks, one-deep queued prompts,
  terminal-native selection/copy surfaces, clearer tool-state styling, and improved
  visualizer/transcript streaming.

### Fixed

- **Headless workflow supervision (spec 71).** Detached workflows now use
  durable orchestrator, fleet, abort-request, and child-status evidence rather
  than a stale-heartbeat kill window. Child stdout inactivity is the only
  cancellation authority; advisory heartbeat liveness is surfaced as healthy,
  degraded, or silent and cleanup reaps every child.

### Added

- **`/workflows resume <workflow-id>`.** Relaunches stalled or failed detached
  workflows against their original orchestrator session history, appending the
  existing captures and returning the durable handle to `launching` until its
  next fresh self-report confirms `running`.

### Removed

- The retired stale-heartbeat multiplier configuration; operators no longer
  tune a second child-cancellation clock.

### Changed

- Child stdout inactivity remains the sole cancellation authority; heartbeat
  evidence is advisory (`healthy`, `degraded`, or `silent`) rather than a second
  kill clock.
- Cleanup now reaps confirmed children and protects against PID reuse and stale
  cross-process state.
- Expanded timeout, reconciliation, cleanup, relaunch, visualizer, TUI, and
  provider-policy regression coverage, together with headless-operation docs.


## [0.15.5] — 2026-08-31

**Provider stream-disconnection recovery.**

### Added

- Typed provider stream-disconnection classification and a one-shot,
  pre-commit fresh-connection retry path.
- Provider stream first-progress and idle deadlines, plus headless child
  heartbeat supervision and typed failure-envelope fields.
- Deterministic recovery, ModelPool, session, subprocess, and Textual TUI
  regression coverage.

### Fixed

- A long-running local tool or sub-agent wait no longer trips the provider
  stream idle deadline.
- The TUI now receives and renders the safe `stream_reconnecting` boundary
  before a fresh provider request begins.

---

## [0.15.4] — 2026-09-08

**Quiet CLI startup.**

### Fixed

- Removed routine model-catalog startup log records from the interactive CLI
  launch path, so they do not print before the TUI takes over the terminal.
- Suppressed LangGraph's known `allowed_objects` pending-deprecation warning at
  CLI startup while leaving unrelated dependency warnings visible.

---

## [0.15.3] — 2026-09-08

**Credential-free self-updates.**

### Fixed

- `slo update` now always uses the public repository URL and never injects
  `SLO_USERNAME`, `SLO_TOKEN`, deploy-token aliases, or personal-access-token
  variables into the pipx VCS requirement. This matches the public installer
  behavior introduced in v0.15.2 and prevents credentials from appearing in
  update output or process arguments.

---

## [0.15.2] — 2026-09-08

**Public, credential-free installer distribution.**

### Changed

- The Cloudflare Worker deployment helper now retrieves the canonical public
  `install.sh` directly from GitLab without an operator GitLab token.
- The hosted installer uses the public repository URL and never injects,
  persists, or exposes deploy-token/PAT credentials, including when legacy
  credential variables remain in an installer's environment.
- Docker installer smoke coverage now validates the public path without
  forwarding deployment credentials.
- Installation documentation and command examples now use the credential-free
  `curl -fsSL https://get-slo.sh/install.sh | bash` flow.

### Removed

- Deploy-token and personal-access-token handling from `install.sh` and the
  Cloudflare installer deployment flow.

---

## [0.15.0] — 2026-08-28

**Clean-room Git diff viewer, terminal-safe transcript copying, and safe large-image reads.**

Three feature streams land together in this minor release. The TUI gains a
focused `/diff` review screen backed by an extractable clean-room diff core and a
matching `show_git_diff` agent tool. Transcript text becomes copyable in
terminals where Textual could not previously select nested Markdown renderables,
at the cost of a `textual >= 8.2.7` floor. The `read` tool now bounds image
payloads before they reach the provider and stores a compact image reference in
durable history instead of stringified base64.

### Added

- **`/diff <repository-relative-path>` slash command and `GitDiffScreen`** — opens a
  full-screen, read-only review of one session-workdir file against `HEAD`. The
  default unified layout uses high-contrast red removed rows and green added rows,
  scrolls vertically, and keeps an optional synchronized side-by-side mode (`s`),
  wrapping (`w`), accessible line annotations (`a`), and `Escape` to return to the
  transcript.
- **Clean-room `slodiff` core** (`src/tui/slodiff/model.py`, `src/tui/slodiff/view.py`) —
  an extractable diff model and Textual widget built only from stdlib `difflib` plus
  Textual, with syntax highlighting and inline replacement spans. No third-party diff
  library is vendored or imported.
- **`GitDiffContentService`** (`src/tui/git_diff_content_service.py`) — safe
  HEAD-versus-worktree content loader that resolves nested Git roots against the
  session workdir, accepts UTF-8 text up to 1 MB per side, and rejects absolute
  paths, `..` traversal, and `.git` paths.
- **`show_git_diff` agent tool** (`src/agents/tools/show_git_diff.py`) — returns the
  same validated before/after content as JSON, raising the default bundle from 9 to
  10 tools. The tool is process-working-directory scoped; `/diff` is
  session-workdir scoped. Neither surface modifies the repository. A vendored
  `skills/tui/slodiff/SKILL.md` documents usage.
- **Per-response Copy control on assistant transcript blocks** — a right-aligned
  control on every assistant block copies the full agent response even in terminals
  where nested Markdown renderables cannot be selected. It stays disabled until an
  answer arrives, copies only the raw response, activates by click or Enter/Space,
  and shows transient "Copied" feedback. Implemented as a `Static`-based interactive
  control rather than a Textual `Button`, because affected terminal backends painted
  the button frame but not its label.
- **Drag-select auto-copy for transcript text** — releasing a mouse drag over the
  transcript copies the selected range with no keystroke. Delivery tries the local
  clipboard (`pyperclip`) first and always falls back to an OSC 52 escape, so copy
  works locally and over SSH/tmux. The existing `ctrl+shift+c` / `meta+c` binding
  still copies the focused block, prompt selection, or visible transcript, and now
  also emits OSC 52.
- **`LiteralTextStatic`** (`src/tui/widgets/literal_text_static.py`) — a `Static`
  with `markup=False` used for every plain-text transcript surface, so type hints
  (`list[str]`), timestamps, JSON, and regex spans render literally.
- **In-memory image resizing in the `read` tool** — JPEG, PNG, GIF, and WebP inputs
  are bounded to a 1568 px longest edge with aspect ratio preserved before base64
  encoding. Images already within the bound retain their original bytes, and source
  files are never modified.
- **`ImageResizeResult` and `ToolResultDAO`** — keep the live multimodal image block
  separate from a durable image reference. The executor attaches the reference to
  `ToolMessage` metadata.

### Changed

- **`textual` floor raised to `>=8.2.7,<9.0.0`** (from `>=0.74,<1.0`) — required for
  Textual's native selection API. A consequence of that version is that `Static`
  treats `[...]` in a string as console markup, which is why plain-text transcript
  surfaces now route through `LiteralTextStatic`.
- **`pyperclip (>=1.11.0,<2.0.0)` added as a dependency** — local clipboard delivery
  for the copy paths, with OSC 52 as the always-present fallback.
- **Durable history stores a compact image reference** — history tracing persists
  `[image attached: <name>, <WxH>, ref <absolute_path>]` instead of stringified
  base64. Resumed sessions keep a useful reference without inflating context or
  token estimates; projector and token-estimator behavior are unchanged.
- **`AGENTS.md`, `README.md`, and `docs/RESEARCH.md`** — updated for the 10-tool
  default bundle, the `/diff` command, the `slodiff` layout, the copy behavior and
  its `textual` pin, and the image-read/durable-history contract.

### Fixed

- **Oversized image reads fail cleanly instead of being rejected by the provider** —
  the 5 MiB encoded-image limit is enforced. A dense image still over the limit after
  resizing gets one JPEG fallback re-encode; if the fallback is still over the limit,
  the read returns a clear error rather than emitting a payload the provider will
  reject.
- **Empty agent responses cannot be copied** — the Copy control is guarded against
  activation before an answer exists, and restores its label after transient
  feedback.

### Verification

- Default suite green: 3,173 tests passed; 323 feature and impacted tests passed;
  feature-scoped Black and mypy checks passed.
- New coverage includes `tests/tui/slodiff/test_model.py`,
  `tests/tui/slodiff/test_view.py`, `tests/tui/test_git_diff_content_service.py`,
  `tests/tui/test_git_diff_screen.py`, `tests/tui/test_slodiff_import_regression.py`
  (startup import containment), `tests/agents/tools/test_show_git_diff.py`,
  `tests/tui/test_selection_copy.py`, `tests/tui/test_selection_copy_e2e.py`,
  `tests/tui/test_literal_text_static.py`, `tests/tui/test_textual_version.py`,
  `tests/agents/tools/test_image_content.py`, and
  `tests/agents/slo_agent/test_agent_image_history.py`.

## [0.14.18] — 2026-08-16

### Added
- Context-window inspection and manual compaction, including projector-faithful usage snapshots, model capacity handling, transactional history compaction, and `/context-window` and `/compact` commands.
- TUI usage footer support and bounded context-window refresh behavior.

### Fixed
- Preserved replay history cursors during transcript hydration.
- Fixed a transcript-window liveness leak that could delete the user's active message.

All notable changes to **slo** are documented here. This project adheres to
[Semantic Versioning](https://semver.org/) (pre-1.0: minor versions may carry
breaking changes).

## [0.14.17] — 2026-08-15

**Unified provider-error classification for transient-failure retries.**

Slo could not recover from OpenAI's status-less "Our servers are currently overloaded" `APIError`. On a single-model session the iteration-retry predicate matched only `"rate limit"` / `"429"` text and never consulted the shared error classifier, so the overload error fell through to LLM recovery — the log showed `run_recovering` → same overloaded model → `run_failed` instead of a bounded delayed retry. All three failure paths (single-model iteration retry, `ModelPool` route-switching, and `RecoveryPolicy`) now share one classifier.

### Fixed

- **Status-less OpenAI overload errors take a bounded delayed retry** — the OpenAI classifier maps the stable overload wording (`"our servers are currently overloaded"`) to `TRANSIENT_PROVIDER_FAILURE` when the SDK exposes no HTTP status. The session now emits `run_retrying` and, after the configured budget (2 retries → 3 attempts), a terminal `run_failed` — never a `run_recovering` observation routed back to the overloaded model.
- **Single-model sessions can classify provider errors at all** — `SloAgentSession._resolve_active_provider` resolves a single model's provider via `provider_for_model` rather than reading only a pool's `active_provider`, so sessions without a `ModelPool` reach the classifier.
- **Text-only rate limits still classify correctly** — `_classify_by_message_text` restores the provider-agnostic `"rate limit"` / `"429"` heuristic as a last-resort fallback after status-code checks. Folding the old string predicate into the classifier (rather than deleting it) prevents the two regressions this unification would otherwise introduce.

### Changed

- **`CreditExhaustionPolicy` → `ProviderErrorClassifier`** — renamed to reflect the widened taxonomy, which now owns credit exhaustion, rate limits, and transient provider failures. The old name is retained as a backward-compatible alias.
- **`_is_iteration_retryable_error` taxonomy-driven** — `RATE_LIMITED`, `TRANSIENT_PROVIDER_FAILURE`, and `AllModelsExhaustedError` are treated as wait-and-retry; `CREDIT_EXHAUSTED`, auth, and validation failures stay terminal. The no-replay-after-visible-output guard is preserved.
- **`AGENTS.md`** — provider-error handling section updated to describe the unified classifier.

### Verification

- Full non-E2E suite green, including new coverage in `test_credit_exhaustion_policy.py`, `test_recovery_policy.py`, `test_pool_fallback_e2e.py`, and `test_session_rate_limits.py`.

## [0.14.16] — 2026-08-04

**Model catalog spec-54: Claude Opus 4.8, Sonnet 4.6, Haiku 4.5, and 1M-context variants.**

Introduces four first-class Anthropic model entries aligned to spec-54, a `ModelCatalogService` API-model-name resolution layer, and comprehensive test coverage. The provider default shifts to `claude-opus-4-8-1m-context` (1M input context window). Existing sessions that stored a model name continue to work via the catalog alias mechanism.

### Added

- **Four spec-54 first-class model entries** — `claude-opus-4-8`, `claude-opus-4-8-1m-context`, `claude-sonnet-4-6-1m-context`, and `claude-haiku-4-5` are now registered in `SeedModelCatalog` with canonical names, display names, runtime profiles, and reasoning-level support flags.
- **`ModelCatalogEntryDAO.api_model_name`** — optional field that records the provider API model ID when it differs from the canonical Slo model name. `claude-opus-4-8-1m-context` and `claude-sonnet-4-6-1m-context` send their base model IDs (`claude-opus-4-8` / `claude-sonnet-4-6`) to Anthropic; `claude-haiku-4-5` sends the dated ID `claude-haiku-4-5-20251001`.
- **`ModelCatalogService.api_model_name_for`** — resolves a canonical name or known alias to the API model ID that must be sent to the provider. Raises `ValueError` on unknown names, supporting both API-key and Claude Code OAuth lanes.
- **1M-context runtime profiles** — `claude-opus-4-8-1m-context` and `claude-sonnet-4-6-1m-context` expose a 1,000,000-token context window; base variants stay at 200K. Opus variants carry the 128K output ceiling; Sonnet 1M and Haiku carry 64K.
- **`xhigh` reasoning support flags** — both Opus 4.8 variants support `xhigh`; Sonnet 1M and Haiku 4.5 do not.
- **Anthropic provider default updated** — `provider_default_models()` now returns `claude-opus-4-8-1m-context` as the Anthropic landing model.
- **TUI picker updated** — `model_suggestion_entries` and `model_catalog` surfaces include all four spec-54 entries with correct display names.
- **`_build_anthropic` API-model-name resolution** — `LLMFactory` resolves the catalog API model name before constructing the LangChain chat object, so 1M-context and dated-API variants are sent to Anthropic with the correct model string.
- **Full test suite for spec-54** — `test_model_catalog_seed.py`, `test_model_catalog_service.py`, `test_ai_model_config.py`, `test_base.py`, `test_provider_for_model.py`, and `test_model_catalog.py` cover catalog entries, display names, runtime profiles, API-model-name resolution, alias inheritance, `LLMFactory` integration, TUI picker projection, and provider-default landing model.

### Changed

- **`MODEL_DEFAULTS`** (`agents/base.py`) — extended with spec-54 context-window and max-token entries for all four new models.
- **`environments/.env.template`** — model-related example values updated to reference spec-54 model names.
- **CLI `--model` help text** — example updated to `claude-opus-4-8`.

### Verification

- All spec-54 model tests pass alongside the existing suite.
- `ModelCatalogService.api_model_name_for` resolves correctly for API-key and Claude Code OAuth lanes.
- `git diff --check` passes.

## [0.14.15] — 2026-08-04

**Transcript window reliability: untruncated user turns, force-revealed submits, and lazy scrollback.**

Fixes the regressions exposed when a long Textual transcript exceeds its mounted-widget window, while retaining the bounded live-rendering behavior introduced in v0.14.13. User prompts now remain fully readable, prompt submission reliably returns the viewport to the live end of the transcript, and scrolling to the top can lazily restore older evicted session history.

### Fixed

- **User turns never collapse or truncate** — `UserMessageBlock` now has a single full-text render path. The global expand/collapse control deliberately leaves user blocks unchanged, including newly submitted and replayed turns after collapse-all has been selected.
- **Submitted prompts are always visible** — a deliberate user submission clears history-browsing mode, force-reveals the new block, and keeps the follow latch armed through the post-layout bottom pin. This prevents an evicted/live-stream transcript from leaving a newly submitted prompt below a stranded viewport.
- **Follow-state race at assistant and tool mounts** — assistant and tool blocks capture the follow decision before mounting and transcript-window enforcement, then restore it afterward. The snapshot therefore reflects whether the user was following before new content changed the scroll geometry.
- **Long-workflow timeout defaults** — the orchestrator stream inactivity default is now **10,800 seconds (3 hours)** and the child sub-agent stdout inactivity default is **7,200 seconds (2 hours)**. Runtime consumers, documentation, orchestration prompts, and default-value regression tests now agree.
- **Detached-launch test isolation** — normal launch-path tests explicitly clear inherited `SLO_WORKFLOW_ID`; depth-guard tests continue to assert that nested detached launches are refused.

### Added

- **Lazy scroll-to-top history loading** — `TranscriptScroll` emits a typed near-top crossing message that starts a single-flight history load. The TUI re-reads ordered `TranscriptEntryDAO` history, prepends the batch immediately before the canonical entry cursor in chronological order, restores the scroll anchor after layout, and updates/removes the earlier-history summary accurately.
- **Back-scroll mode** — loading older history suspends normal top eviction until the user submits another prompt or clears the transcript, so requested scrollback is not immediately evicted again.
- **Complete replay prepend support** — `before=` insertion is propagated through user, assistant, tool, turn-separator, note, adapter, and raw transcript write paths, preserving transcript ordering for every replayed entry shape.
- **Regression coverage for small transcript windows** — focused Textual tests reduce `TRANSCRIPT_WINDOW_SIZE` to exercise eviction quickly and cover collapse immunity, stranded-viewport recovery, continued streaming follow, canonical cursor/batching behavior, single-flight loading, anchor preservation, summary lifecycle, back-scroll resets, and replayed separator/note placement.

### Verification

- `2955 passed, 4 deselected` — complete non-E2E test suite.
- Targeted mypy checks pass for changed timeout/orchestration runtime modules.
- `git diff --check` passes.

## [0.14.14] — 2026-08-02

**Clarified the `feature-specifications` skill: dual-mode specs by default + readability mandate.**

Documentation-only update to `skills/design-and-analysis/feature-specifications/SKILL.md`. No runtime or code behaviour changes.

### Changed

- **Default workflow reformatted** — the pre-hook → skill → post-hook sequence is now a bulleted `**Default workflow:**` block instead of an inline sentence, so the mandatory ordering is easy to scan.
- **Spec mode selection is now dual-mode by default** — every non-trivial feature specification must include **both** Mode A (business / product) and Mode B components unless the user explicitly asks for only one. Single-mode selection remains available on request and must still be recorded in the PRE-Hook Context Bundle. This replaces the previous "choose exactly one mode before drafting" rule.
- **Readability mandate added to the O'Reilly-chapter opening rule** — specs must mix narrative, numbered steps, ASCII diagrams, and tables to orient the reader; avoid silent code dumps or silent prose; and every behavioural claim must be grounded in a real code sample with a `file:line` citation. The document is explicitly framed as being for both the user and the AI, emphasising clarity.

## [0.14.12] — 2026-07-26

**Tolerant `spawn_sub_agents` task parsing (sub-spec 58.a) + TUI performance root-cause analysis.**

Fixes a class of orchestrator failures where the LLM emits a malformed `tasks_json` argument for `spawn_sub_agents` — a valid JSON array followed by trailing content, a double-encoded string, a markdown-fenced block, two concatenated arrays, or duplicate task ids. Previously `json.loads` rejected the entire payload with `JSONDecodeError: Extra data`, failing the whole sub-agent batch even though the intended tasks were recoverable. The orchestrator now recovers the intended tasks, records which tolerances it applied, and only errors when no task object can be salvaged.

### Added

- **Tolerant `tasks_json` parser** (`orchestrator/task_payload.py`, sub-spec 58.a) — a pure text-to-dicts layer, `parse_tasks_json` → `TasksJsonParseDAO`, that strips markdown JSON fences, decodes double-encoded strings, ignores trailing prose after a complete array, merges two concatenated arrays, drops duplicate task ids (keeping the first), and returns human-readable `recovery_notes` for every tolerance applied. It errors cleanly on empty input, non-JSON garbage, or JSON with no objects. The module knows nothing about `SubAgentTaskDAO` or the pool, so it stays independently testable.
- **`SubAgentTaskResolutionDAO`** (`orchestrator/dao.py`) — typed result of resolving `spawn_sub_agents` input into validated tasks: `tasks`, `recovery_notes`, and `error` (set only when the input cannot be resolved into tasks).
- **TUI performance root-cause analysis** (`docs/tui-performance-degradation.md`) — a standalone write-up of why the Textual TUI slows down as a conversation grows (an unbounded, non-virtualized transcript that forces an O(N) full compositor reflow on every keystroke and streamed token, plus an O(m²) Rich Markdown re-parse while streaming a single answer), grounded in framework-level `file:line` citations against Textual 0.89.1.

### Changed

- **`spawn_sub_agents` argument resolution** (`orchestrator/spawn_tool.py`) — `resolve_sub_agent_tasks` now accepts either a native `tasks` array or a legacy `tasks_json` string, builds `SubAgentTaskDAO`s from the tolerantly-parsed dicts, surfaces recovery notes, and follows error-JSON-never-raise semantics on every failure path. The OpenAI tool schema exposes the nested-array `tasks` shape, and neither task input is required.

### Tests

- New `test_task_payload.py` (the tolerant-parse matrix: clean array, single-object wrap, markdown-fence strip, double-encoded decode, trailing-prose ignore, concatenated-array merge, duplicate-id drop, and the empty / garbage / no-object error paths) and `test_spawn_tool_schema.py` (native array vs `tasks_json` string, neither-required, and the nested-array OpenAI tool shape); expanded `test_spawn_tool.py`, `test_workflow_routing_e2e.py` (native-tasks dispatch + corrupt-`tasks_json` recovery scenarios), and `test_default_orchestrator_prompt.py`.

## [0.14.11] — 2026-07-22

**Explicit orchestrator routing (spec 56) + non-blocking dynamic workflows (spec 57).**

**Spec 56** restores "dynamic workflows" to sync in-session execution and introduces the detach qualifier as the only route to `launch_workflow`. An unqualified "dynamic workflows" request now blocks the TUI and runs the workflow phases in the current session via `spawn_sub_agents`; only a request carrying an explicit detach qualifier — the word "headless", "detached", or "independent" applied to the dynamic-workflows request or to a named workflow ("headless dynamic workflows", "detached dynamic workflows", "independent dynamic workflows", or detach wording "in the background" / "without blocking") — routes to a single `launch_workflow` call. Detached orchestrators no longer receive `launch_workflow` (structural guard) and refuse recursion via `SLO_WORKFLOW_ID` (depth guard), closing the three-level cascade observed in session `7222023f-db7a-4d68-98b6-013551e101c6`.

**Spec 57** built the headless-workflow machinery: the `launch_workflow` tool, the workflow handle registry, the `WorkflowNotifier`, the TUI receive path, and the `/workflows` slash command — all described below.

### Refactored

- **Detached-workflow TUI receive path** — split the previously app-local lifecycle logic into `src/tui/workflows/`:
  - `dao.py` validates lifecycle payloads and `launch_workflow` results into typed data and UI effects without Textual, filesystem, or launcher side effects;
  - `service.py` (`DetachedWorkflowAppService`) reconciles and advances durable workflow handles, maintains the live-workflow cache used by resume hints, and returns typed effects;
  - `renderer.py` (`DetachedWorkflowRenderer`) owns visualizer launch de-duplication, launcher calls, and success/fallback transcript notices through narrow Protocol ports.
  `SloTUI` now composes these collaborators and routes events rather than parsing workflow JSON, changing handles, or launching detached visualizers itself.
- **Receive-path resilience and regression coverage** — malformed/error launch JSON, malformed lifecycle payloads, missing handles, illegal transitions, and handle-store failures are safe no-effect paths that do not interrupt inbox delivery. Terminal lifecycle events reset only the visualizer launch guard, allowing later workflow runs to launch a fresh window without opening one at terminal delivery.
- **Operator-facing lifecycle documentation** — clarified that inbox delivery requires enabled filesystem-backed session history because detached processes write the cross-process inbox; expanded `SessionOwnershipLeaseStore` documentation to explain acquire/renew/release, expiry, and TUI hand-off behavior.

### Added

- **`launch_workflow` tool** (`orchestrator/launch_tool.py`) — detached spawn
  with `start_new_session=True`, non-secret `SLO_*` env allowlist,
  handle-file-before-spawn crash safety, live-workflow cap
  (`SLO_MAX_DETACHED_WORKFLOWS`, default 2), and error-JSON-never-raise
  semantics on every failure path (capture files, spawn, handle writes). An
  operator abort landing mid-spawn is honoured by reaping the fresh process
  group. Depth guard: refuses (error JSON, no spawn) when `SLO_WORKFLOW_ID` is
  present in the process environment.
- **Workflow handle registry** (`orchestrator/workflow_registry.py`) —
  `WorkflowHandleDAO` + `WorkflowHandleStore` (atomic 0600/0700 writes,
  legal-transition table, pid-liveness `reconcile` with a 30 s launch grace
  window, path-safe workflow ids) and the read-only `workflow_status` tool.
- **`WorkflowNotifier` + `slo run --notify-session <sid>`**
  (`orchestrator/notifier.py`, `cli/headless.py`) — the headless runner taps
  its own event stream and enqueues durable inbox messages: `workflow_started`
  and per-phase `workflow_phase_update` as `context_note`, terminal
  `workflow_completed`/`workflow_failed` as `chat_turn`. Enqueue failures are
  swallowed; without the flag, headless behaviour is byte-identical.
- **`context_note` delivery mode + `workflow_update` history events** — claimed
  notes render a `⊛` line AND persist a synthetic completed turn (idempotent on
  inbox `message_id`) that `SessionHistoryProjector` includes in model context
  as `[workflow update] …`, in true chronological position, surviving
  `--resume` (resume context is golden-equal to live context). New session API
  `SloAgentSession.record_workflow_update`.
- **TUI receive path** (`tui/app.py`) — visualizer retargeted to the
  orchestrator's session id from the `launch_workflow` tool result (fallback:
  the `workflow_started` note on resume), one window per orchestrator session;
  claimed notes advance the durable handle state; mount-time reconcile; the
  exit hint lists live workflows; `^C`/`/abort` keep today's
  current-turn-only meaning.
- **`/workflows` slash command** (`/wf`) — reconciled list, `abort <id>`
  (SIGTERM to the process group, SIGKILL escalation after 5 s), `dismiss <id>`
  for stalled workflows. `WorkflowCommandService` refuses non-positive pids so
  a never-patched handle can never signal the TUI's own process group.
- **Kill switch** `SLO_DETACHED_WORKFLOWS=0` keeps all dynamic-workflow
  requests in-session via `spawn_sub_agents`.

### Changed

- `SloAgentSession.attach_sub_agent_pool` accepts a `spawn_tools` list;
  `OrchestratorSessionBootstrap.attach` gains `headless: bool = False`; when
  `headless=True` (the `HeadlessRunner --orchestrator` path) `_build_workflow_tools`
  returns `[]` so detached orchestrators structurally cannot call `launch_workflow`
  or `workflow_status`; TUI call site is unchanged and keeps all three tools.
- Orchestrator prompts rewritten (spec 56): unqualified "dynamic workflows" runs
  in-session via `spawn_sub_agents`; only a detach-qualified request routes to
  `launch_workflow`; routing documented across `spawn_tool.py`,
  `launch_tool.py`, `AGENTS.md`, `CLAUDE.md`, `skills/INDEX.md`,
  headless-orchestration / workflows / orchestrator `SKILL.md` files, and
  `docs/SLO_HEADLESS_README.md`.
- Test harness safety: `environments/tests.env` sets `SLO_AUTO_VISUALIZE=0`
  and an autouse fixture in `tests/conftest.py` stubs
  `VisualizerLauncher._default_spawn`, so no test run can ever open real
  terminal windows on the developer's machine (regression-tested).

### Tests

- ~130 new tests across the handle store, launch tool, notifier, headless tap,
  context delivery/projection/replay, TUI receive path, and `/workflows`
  service + router; full suite 2801 passing.

## [0.14.10] — 2026-07-19

**Longer inactivity timeouts for slow, large-context model calls.** The two
inactivity watchdogs that guard against genuinely hung streams were raised so
that legitimately slow turns — big prompts, slow time-to-first-token, long
tool/model lanes — are no longer misclassified as hangs and killed mid-turn.

### Changed

- **`STREAM_INACTIVITY_TIMEOUT_SECONDS` default raised `2400` → `4800`** (40 → 80
  minutes). This is the orchestrator's / main agent's own LLM-stream inactivity
  guard. Overridable via `SLO_STREAM_INACTIVITY_TIMEOUT_SECONDS`. Updated in
  `config/cfg.py` and the `_DEFAULT_STREAM_INACTIVITY_TIMEOUT_SECONDS` fallback
  in `src/agents/slo_agent/sessions/service.py`.
- **`SUBAGENT_INACTIVITY_TIMEOUT_SECONDS` default raised `1800` → `3600`** (30 → 60
  minutes). This is the child sub-agent stdout inactivity guard
  (`CHILD_INACTIVITY_TIMEOUT_SECONDS`). Overridable via
  `SLO_SUBAGENT_INACTIVITY_TIMEOUT_SECONDS` (alias
  `SLO_SUBAGENT_INACTIVITY_TIMEOUT`). Updated in `config/cfg.py` and
  `src/agents/slo_agent/orchestrator/process.py`.
- Both values remain env-overridable; only the shipped defaults changed.
- Synced the shipped-default documentation to the new values: the orchestrator
  runtime prompt (`orchestrator/spawn_tool.py`), `README.md`,
  `docs/SLO_HEADLESS_README.md`, the `headless-orchestration` skill, and
  `scripts/validate_recovery.py`.

### Tests

- Updated the shipped-default assertions in `tests/config/test_cfg.py`,
  `tests/agents/slo_agent/orchestrator/test_process.py`, and
  `tests/agents/slo_agent/test_session.py` to expect `4800.0` / `3600.0`.

## [0.14.9] — 2026-07-19

**Automatic live visualization + a richer, resizable workflow visualizer.** When
an orchestrator-backed TUI session spawns its first sub-agent, Slo now opens
`slo visualize` in a separate terminal window automatically and keeps it following
the run — operators no longer have to notice a workflow went headless and open the
viewer by hand. The visualizer UI itself was reworked from an MVP into a themed,
keyboard-resizable, markdown-rendering surface that mirrors the main TUI.

### Added

- **Auto-launch of the workflow visualizer** (`src/tui/visualizer_launcher.py`):
  - New `VisualizerLauncher` opens `slo visualize --session <parent_session_id> --follow`
    in a fresh OS terminal window. macOS drives Terminal.app / iTerm via `osascript`;
    Linux probes common terminal emulators (`gnome-terminal`, `konsole`, `xterm`, …);
    unsupported platforms and spawn failures fall back gracefully.
  - `SloTUI._maybe_launch_visualizer` fires the launch exactly once per run on the
    first `sub_agent_spawned` event, guarded by `_visualizer_launched_for_run` and
    reset in `_cleanup_sub_agent_state`. On failure it writes the manual
    `slo visualize` command into the transcript instead.
  - Only a **non-secret `SLO_*` allowlist** (`SLO_HOME`, `SLO_ENV`, `PYTHONPATH`, …)
    is forwarded into the new window; provider keys and deploy tokens are never
    placed in the world-readable argv.
- **New config flags** (`config/cfg.py`): `SLO_AUTO_VISUALIZE` (default on; set `0`
  to opt out) and `SLO_VISUALIZER_TERMINAL_APP` (choose `Terminal` / `iTerm` on
  macOS or a terminal-emulator executable on Linux).
- **Workflow-summary bar** in the visualizer showing run state and a colour-coded
  tally of sub-agents by status (running / completed / failed).
- **Test coverage**: `tests/tui/test_visualizer_launcher.py`,
  `tests/tui/test_visualizer_ui_enhancements.py`, and new auto-launch cases in
  `tests/tui/test_subagent_event_routing.py`.

### Changed

- **Visualizer UI redesign** (`src/tui/headless_workflow_visualizer.py`):
  - **Keyboard-resizable panes** — `ctrl+←/→` widen/narrow the sub-agent list,
    `ctrl+↑/↓` grow/shrink the diagnostics pane (clamped, applied live). This
    directly addresses the inability to resize the sub-agent (phase) panel.
  - **Themed styling** aligned with the main TUI theme variables
    (`$surface` / `$accent` / `$panel` / `$boost`).
  - **Markdown transcript rendering** — assistant answers and user messages render
    through `rich.markdown.Markdown`, matching the main TUI; sub-agent list entries
    are colour-coded by status.
  - Status bar now reports the current pane sizes.

### Fixed

- The visualizer no longer has to be launched and discovered manually for
  orchestrator (dynamic) workflows started from the TUI.

### Notes

- Version bumped to `0.14.9` in `pyproject.toml`; `AGENTS.md` documents the
  auto-launch behavior and the new resize / rich-rendering surface.

## [0.14.8] — 2026-07-18

Unified model-catalog **latest-model support**: Slo now defines model support once in a canonical `src/agents/model_catalog` package and projects that truth into config, reasoning, provider routing, TUI model surfaces, startup fallback notices, and orchestrator child prompt wiring. This release adds the latest first-class OpenAI, Anthropic, and Kimi lineup while preserving compatibility aliases and keeping the non-e2e suite green.

### Added

- **Canonical model catalog package** (`src/agents/model_catalog/`):
  - `dao.py` — typed catalog, runtime-profile, reasoning-profile, alias, template, discovery, and override DAOs.
  - `seed.py` — committed first-class catalog entries for `gpt-5.5`, `gpt-5.6-luna`, `gpt-5.6-sol`, `gpt-5.6-terra`, `claude-fable`, `claude-mythos`, `kimi-k3`, and `kimi-for-coding-highspeed`, plus retained existing production models.
  - `service.py` — memoized seed/cache/discovery/override load path and canonical entry resolution.
  - `store.py` — cache and override persistence under `~/.slo/global/`.
  - `discovery.py` — best-effort provider discovery merge surface and override application helpers.
  - `prompt_clause.py` — exact-match Kimi task-prompt suffix injection for `kimi-for-coding` only.
- **User-visible invalid-model fallback notice** plumbed from config/session startup into the TUI so a bad saved model preference falls back safely and tells the operator what happened.
- **Catalog-focused regression coverage** across seed data, discovery/override behavior, provider routing, Kimi prompt-clause wiring, startup notices, and TUI `/model` projections.

### Changed

- **Legacy model-support surfaces are now catalog-backed projections**:
  - `config/ai_model_config.py`
  - `src/agents/reasoning_capabilities.py`
  - `src/auth/provider_for_model.py`
  - `src/tui/model_catalog.py`
  - `src/tui/slash_router.py`
- **Session startup and CLI config construction** now preserve and render fallback-notice metadata when a requested model is invalid or compatibility-only.
- **Orchestrator child prompt assembly** now appends the terse Kimi clause only for the exact model name `kimi-for-coding`, not for `kimi-k3` or `kimi-for-coding-highspeed`.
- **Prompt-critical docs** (`AGENTS.md`, `README.md`, `docs/RESEARCH.md`, `docs/SLO_HEADLESS_README.md`) now describe the canonical catalog architecture instead of the older split-table model story.

### Fixed

- **Kimi family temperature handling** now sets `temperature=1` for every canonical `ProviderName.KIMI_FOR_CODING` model, fixing runtime 400s for `kimi-k3` and `kimi-for-coding-highspeed` (`invalid temperature: only 1 is allowed for this model`).
- **Full-suite gate regression** in `skills/presentation/present-as-pdf-book/SKILL.md` by restoring the required `## Guidance` section so the repo default test gate remains green.

### Notes

- `claude-mythos` remains hidden by default and capped at `high` reasoning until availability is confirmed by discovery or operator override.
- Kimi family models remain `off`-only for user-configurable reasoning because the provider does not expose controllable reasoning levels.
- Verification for this release: targeted catalog/tests green, touched-surface mypy green, full non-e2e suite green (`2590 passed, 4 deselected`).

## [0.10.2] — 2026-06-27

Provider **message-contract reconciliation** — fixes a crash where a session
whose model emitted an empty final assistant turn replayed an empty `assistant`
message and the provider rejected the turn with `400 invalid_request_error`
(*"the message at position N with role 'assistant' must not be empty"*).
Independent of compaction. No schema change; backward-compatible.

### Fixed

- **No empty assistant message is replayed.** A turn that ends with an
  `assistant_message` carrying no text and no tool calls (the model produced an
  empty final response after its tool results) no longer projects to an empty
  `AIMessage`. The reconciler drops it, keeping the surrounding tool pair and
  the next user message intact.

### Changed

- **`ToolCallReconciler` → `MessageContractReconciler`** (renamed/broadened from
  0.10.1). It is now the single enforcer of every provider message-contract rule
  on the projected history: drop orphan/id-less tool results, heal dangling tool
  calls, **and** drop empty assistant messages. `_event_to_message` stays a pure
  event→message map; provider legality lives in one place. New provider rules
  are added here.

### Notes

- 6 new/renamed unit tests + 1 projector regression test; full suite green;
  mypy clean on the touched modules. Implements
  `specifications/42-message-contract-reconciliation`.

## [0.10.1] — 2026-06-27

Compaction **cut integrity** — fixes a crash where a compacted session could
replay an orphaned `tool_result` and the provider rejected the turn with
`400 invalid_request_error` (`tool_call_id is not found` on the OpenAI/Kimi
lane). No schema change; backward-compatible with 0.10.0 sessions.

### Fixed

- **The compaction cut never splits a tool span.** `Compacter._find_cut_point`
  replaced its adjacency-only guard (which assumed a `tool_call` and its
  `tool_result` are neighbours) with a span-based **clean-cut** algorithm. When
  the token-driven candidate would compact a `tool_call` while retaining its
  `tool_result` — including a parallel tool-call batch or a `spawn_sub_agents`
  group with interleaved `assistant_delta` / sub-agent lifecycle events — the
  cut moves **up** (compacting slightly more) until each tool group is whole on
  one side. The returned cut is asserted clean via `_is_clean_cut`.

### Added

- **`ToolCallReconciler`** (`history/tool_call_reconciler.py`) — the single
  abstraction that enforces the provider's tool-call/tool-result pairing
  contract on a projected message list, in both directions: it drops orphan or
  id-less tool results (a result whose call was compacted away) and heals
  dangling tool calls (a call with no result). `SessionHistoryProjector`
  delegates to it. Sessions already compacted with a bad cut (pre-0.10.1) now
  load cleanly.

### Notes

- ~12 new/revised unit tests; full suite green; mypy clean on the touched
  modules. Implements `specifications/41-compaction-cut-integrity`.

## [0.10.0] — 2026-06-27

Conversation-tree **auto-compaction**: long sessions now summarise their oldest
history into a `compaction_summary` event when the running token total nears the
model's context window, keeping future turns inside the window instead of
crashing with a provider context-overflow error.

### ⚠️ BREAKING — session event logs are not backward-readable after compaction

This release adds a new persisted history event kind, **`compaction_summary`**,
to `HistoryEventKind`. Once a session is compacted, its
`~/.slo/sessions/history/<id>/events.jsonl` contains a `compaction_summary`
line.

`SessionHistoryEventDAO.kind` is a strict Pydantic `Literal`, so **any slo build
older than 0.10.0 cannot parse a compacted session** — `load_events()` raises a
`pydantic` `literal_error` on the unknown kind and the TUI surfaces it as
`(configuration error: …)`, failing the load of the **entire** session (not just
the one line).

Compatibility is **forward-only**:

- 0.10.0 reads logs written by older builds fine.
- Older builds **cannot** read logs that 0.10.0 has compacted.

**Migration / operator guidance:**

- Upgrade **every** slo install (pipx, dev checkouts) to ≥ 0.10.0 before opening
  any session that may be compacted. A common failure is running a stale global
  `pipx` `slo` against a session a newer dev build already compacted.
- Do **not** downgrade below 0.10.0 after compaction has run on a session.
- A loader-hardening follow-up (skip-and-warn on unknown event kinds, so older
  readers degrade gracefully instead of hard-failing) is tracked separately and
  is **not** included here.

### Added

- **Compaction pipeline** (`src/agents/slo_agent/compaction/`):
  - `CompactionChecker.should_compact()` — pure, local trigger decision.
  - `Compacter` + `CompactionResult` — newest-to-oldest cut-point search
    (never splits a tool_call/tool_result pair; never compacts the first user
    message), LLM summarisation of the compacted slice.
  - `CompactedSessionUpdater` — persists the `compaction_summary` event.
  - `constants.py` — `RESERVED_TOKEN_LIMIT` (16,384), `KEEP_RECENT_TOKENS`
    (20,000).
- **Projector compaction boundary** (`history/projector.py`) — emits the summary
  as a `[Previous conversation summary]` header and replays the retained tail,
  resolving the boundary from `first_kept_entry_id` so the append-only store
  layout keeps the recent context it was meant to.
- **Session wiring** (`session.py`) — `_run_compaction_if_needed()` runs after
  every completed turn and inside the context-overflow error handler
  (`_is_context_overflow_error()`).
- **Migration utilities** (`history/migration/`) — `TokenUsageBackfiller`
  (back-fills `token_usage` on pre-existing events) and `TreeMigrator`
  (`+ MigrationResult`) to adopt flat sessions into the tree layout.
- **Per-model `context_window`** on `config.ai_model_config.MODEL_DEFAULTS` —
  the single source of truth for each model's input window.

### Changed

- `CompactionChecker` now sources context windows from `MODEL_DEFAULTS` instead
  of a hardcoded, Anthropic-only table. This corrects real mis-estimates: the
  default model `gpt-5.4` is **1,050,000** tokens (was treated as 200k),
  `kimi-for-coding` is 262,144 (was 200k → compacted ~62k early), and `gpt-4o`
  is 128,000 (was 200k → would have overflowed before compaction). Claude
  models remain at 200,000 (the 1M window needs the `context-1m` beta header,
  which slo does not yet send).
- `history/filesystem_store.py` imports `TokenEstimator` lazily to keep the
  `history → compaction` dependency one-directional.

### Notes

- ~110 new unit/integration tests; full suite green (1786 passed); mypy clean.
- Adding a value to a `Literal` discriminator is not forward-compatible for
  older readers — see the BREAKING section above.
