# RESEARCH.md — slo-harness

Distilled, durable project knowledge. Not an activity log.

## Background processes never inherit stdin (spec 119)

Every process started for background work gets an empty stdin
(`stdin=asyncio.subprocess.DEVNULL` / `subprocess.DEVNULL`). Slo starts commands and
workflows with `start_new_session=True` (needed for process-group abort), which removes
the kernel's protection against background terminal reads — an inherited stdin lets the
child take key presses meant for the Slo prompt. Reading `/dev/null` returns end of
input at once, so prompting commands exit instead of hanging to the timeout, and piped
or redirected input still wins. Applied to the bash tool (119.a.1) and to workflow and
sub-agent launches (119.a.2). Deliberate stdin pipes (agent↔Claude transport, the
capture writer's `read_fd`) are not inherited stdin and stay as they are; the plugin
installer and Claude sign-in check name no stdin and are not yet examined (spec 119 §7).

## Release installer timeouts

The 120-second pytest thread watchdog applies even while Python waits on a longer
subprocess timeout. Keep the default for ordinary tests. Give only the real release
installer scenarios enough time for their sequential commands, then budget the
GitLab job for all cases it runs plus dependency setup and wheel building:

| Job | Pytest budget per case | Job ceiling |
| --- | --- | --- |
| Docker matrix | 65 min (60 min container) | 90 min per image |
| Hosted Linux / macOS | 40 min (30 min install plus download and launch) | 60 min |
| Direct pipx recovery | 70 min (two 30 min installs plus probes) | 165 min for pip and uv together |

A runner maximum can truncate these YAML timeouts. Check `CI_JOB_TIMEOUT` (seconds)
printed before pytest on a tagged run; if lower, check the assigned runner's maximum
rather than weakening the installer assertions. macOS remains disabled by its job rule.

## Claude bridge: refused tool calls (spec 114)

Source: `Specifications/projects/slo/specifications/114-claude-bridge-bug/overview.md`.

- The Claude CLI runs its own model loop. It refuses some tool calls itself and answers the
  model with an `is_error` tool result: built-in tools (e.g. `Bash`) and Slo tool calls whose
  input is not parseable JSON (`InputValidationError`). Slo never receives an MCP call for them.
- `NativeResponseAssembly._complete` (`slo/src/bridges/claude/sdk/response.py`) skips refused
  calls and the runtime keeps reading the same invocation (`ClaudeResponseClosedDAO`). Do not
  send the model a second error for them.
- The CLI echoes unparseable input as `{"__unparsedToolInput": {"raw": <exact text>, "len": n}}`.
- Still fatal: a tool call in a response without `stop_reason = "tool_use"` (cut off), readable
  JSON that breaks argument rules (non-object, NaN/Infinity, bad id), mismatched echoes.
- Five consecutive responses holding an unreadable call fail with `tool_input_malformed`
  ("Claude sent unreadable tool input 5 times in a row."; `MAX_REJECTED_RESPONSES_IN_A_ROW`). The runtime's post-submission wrapper
  still reports the code as `submission_uncertain`; the message keeps the cause.
- `config.logger` text format drops `extra=` fields; put `key=value` pairs in the message.
- Diagnosing a generic "Malformed or unfinished Claude response": read the raw native transcript
  in `~/.claude/projects/<cwd>/<native-session>.jsonl`; Slo history does not hold native blocks.

## Slo Desktop moved to slostack/slo-desktop (2026-12-07)

- The Electron app left this repository: it lives at https://gitlab.com/slostack/slo-desktop with its
  history, its own `vX.Y.Z` tags and GitLab releases, its own CI and its own RESEARCH.md. It moved because
  desktop work kept conflicting with the other workstreams here.
- What stays here: `slo desktop-helper` (`slo/src/desktop/`), the session host
  (`slo/src/agents/slo_agent/session_host/`) and their wire protocols. The desktop's
  `src/main/helper/helperContract.ts` and `src/main/sessionHost/hostContract.ts` mirror them, so a protocol
  change needs a matching MR in slo-desktop, released together.
- The desktop notes below stay because they explain the helper and host contracts. A path `slo-desktop/X`
  in them now means `X` in slostack/slo-desktop.

## Slo Desktop (spec family 113)

Source: `Specifications/projects/slo/specifications/113-desktop/` (overview + 113.a.2.1–4).

### Ubiquitous language

| Term | Meaning |
|---|---|
| Session | One Slo conversation; `$SLO_HOME/sessions/history/<uuid>/`. |
| History event | One line of `events.jsonl`, rising `sequence`. The chat is built **only** from history. |
| Channel | `$SLO_HOME/channels/channels.db`; prompts travel as prompt rows, answers as reply rows. |
| Lease | `owner.json`; names the one process (TUI or session host) running a session's queue. |
| Session host | `slo session-host`: the TUI minus the screen (lease + `ChannelPoller`). |
| Desktop helper | `slo desktop-helper`: reads stores, sends prompts. Never runs an agent. |
| Session state | `live` (lease + fresh participant), `headless` (fresh participant only), `stopped`. |

### Architecture decisions

- Electron app is TypeScript; Python only where code touches Slo-owned data.
- Two stdio JSON-lines protocols: helper (`slo/src/desktop/protocol.py`) and host
  (`slo/src/agents/slo_agent/session_host/protocol.py`).
- Bridge types have one owner: `slo-desktop/src/shared/contract.ts` (camelCase, zod).
  snake_case ↔ camelCase conversion lives only in `src/main/helper/helperContract.ts`.
- IPC handlers return a `BridgeResult` envelope instead of throwing (Electron flattens
  thrown errors to strings). The **preload also returns envelopes** (`SloDesktopPreloadBridge`):
  `contextBridge` copies a rejected Error without custom properties, so `code` would be lost.
  The renderer's `createDesktopBridge` is the one place that throws `DesktopBridgeError{code}`.
  Renderer tests with an in-process scripted bridge cannot catch this — test the envelope path.
- Sandboxed preload must be CommonJS: `electron.vite.config.ts` emits `preload/index.cjs`.
  It must also **bundle** its deps (`externalizeDeps.exclude: ['zod']`): electron-vite
  externalizes deps by default, and a sandboxed preload cannot `require` node_modules —
  the build passes but `window.sloDesktop` silently never appears.
- A failed Node `spawn` emits `error` (pid undefined) then `close` with no `exit`;
  `LineProcess` reports exit on `close`, or `EXIT_DRAIN_TIMEOUT_MS` (1 s) after `exit` when a
  grandchild keeps stdout open. Stdout after the reported exit is dropped.
- Helper follow subscriptions live until `stop_following`, so the window that asked owns them.
  `registerSessionIpc` releases them (`FollowRegistry.releaseAll`) on window close, main-frame
  navigation that is not same-document, and `render-process-gone`.
- Electron denies every permission request. Window opens go to the default app only for `https:`,
  `http:` and `mailto:` (`isExternalLinkUrl`).
- A Finder-launched macOS app does not inherit the shell `PATH`; set `SLO_DESKTOP_SLO_PATH`.
- Session hosts are spawned from the **desktop's own folder**, like the helper, and enter `--workdir`
  themselves (`enter_project_folder`). Spawning in the project folder let a pyenv shim read that folder's
  `.python-version` and run an older `slo` without `session-host`: the helper worked, New session failed.
  The host must still `chdir`: the agent's tools (`bash`, `ls`, `grep`, `find`) run in the process folder.
- Desktop-owned state (hidden sessions, preferences) lives in `desktop.db` via
  `node:sqlite` in Electron main only. Session liveness always comes from Slo.

### History event facts the chat fold depends on

- Stored `assistant_delta.delta_kind` values: `thinking_start|thinking_delta|thinking_end|text_start|text_delta|text_end`.
- `*_end` deltas carry the **final** block text: replace, don't append (else doubled text).
- `tool_output_update` carries a full **snapshot** (`ToolOutputUpdateDAO.content_snapshot`), not a delta
  (spec 113.a.2.1 §5.6 rule 5 said "appends"; the code replaces).
- `tool_call.text` repeats streamed answer text; don't render it.

### Renderer pitfalls

- DOMPurify `ALLOWED_URI_REGEXP` tests **every** attribute value (strips `target`, `rel`, `start`);
  restrict only `href`/`src` with an `uponSanitizeAttribute` hook instead.
- Vite dev injects CSS as `<style>`; the strict `style-src 'self'` blocks it, so the dev-only
  `transformIndexHtml` adds `'unsafe-inline'` + `connect-src ws://localhost:9911 ws://127.0.0.1:9911`.
  Prod CSP is strict. The dev server binds `127.0.0.1`, never `0.0.0.0`.
- Block open state (`<details>`) is keyed by session, turn and block: block keys such as
  `thinking:iteration-1` repeat across turns and sessions.
- Session list reads can answer out of order. Each read is numbered and only a newer answer applies.

### Slo-side ownership (Python)

- Session state rule (live / headless / stopped) lives only in `LiveSessionFinder._availability_for`
  (`src/desktop/sessions/finder.py`). Freshness = participant `last_seen_at` ≤ 15 s. Stopped sessions
  report `idle` without reading history; corrupt `session.json` files are skipped, not fatal.
- `owner_kind` is a **required** keyword on `acquire`/`renew`; lease TTL (30 s) and heartbeat (10 s) are
  defined once in `ownership.py` and shared by the TUI and the session host.
- A host's heartbeat is stopped by an Event and **awaited**, never cancelled: cancelling a task inside
  `to_thread(renew)` frees the asyncio lock while the thread can still rewrite `owner.json` after `release`.
- `lease_lost` stops delivery with `close_participant=False`: closing the shared agent participant would close
  the new owner's queue. A renew refused as owned-elsewhere stops the host at once.
- A new host calls `SloAgentSession.ensure_history_session()` after the lease claim and before `ready`; without
  `session.json` the finder cannot see the session and sends are refused.
- JSON-lines stdio framing lives in `src/utils/json_line_stdio.py` (shared by helper and host). A writer holds
  its lock until the write thread finishes, so a cancelled follow cannot interleave frames.
- Open follow-up: `HostTurnRunner` skips the TUI's workflow-handle reconciliation (`_advance_workflow_lifecycle`).
- Interactive session config (TUI and session host) has one owner: `src/cli/session_config.py:InteractiveSessionConfig`.
  Terminal-event → outcome mapping has one owner: `channel_delivery/turn_runner.py:TurnOutcomeTracker`.
- `stop_channel_delivery` **awaits** an in-flight run; `SessionHost.shutdown` calls `poller.cancel_current()` first
  so the run ends as `run_aborted` instead of waiting for the model.
- A durable close cancels pending **operator (`user`) rows** and keeps agent/system rows
  (`ParticipantDAO.admits_message_from`). Desktop prompts are operator rows: a prompt queued behind a running
  turn is cancelled when the host (or a TUI) stops. Spec 113.a.2.4 §6.3 "queued prompts stay" holds only for
  scheduler/system prompts.
- The helper opens `ChannelGateway` (migrate + prune on open); it is not strictly read-only.
- `tests/compat/released_scripts.py` runs against a **released** Slo checkout: never repoint it to new modules.

### Model and reasoning settings (113.a.2.5)

- Settings travel as rows in the session's `messages` log: `configure` (desktop request, pending, coalesce key
  `settings`) and `configured` (owner record, accepted on insert, sender = recipient = the agent participant).
  The newest `configured` row is the session's settings; prune always keeps it. Schema V4 rebuilt `messages`
  only to widen the `message_type` CHECK. List reads skip unknown types (`_messages_from_rows`).
- An agent participant id **is** its conversation id (`ParticipantDAO.conversation_session_id`), so one id
  places a record in the same log order as the session's prompts.
- Every owner with `auto_run` writes a `configured` row on poller start. Code and tests that read a
  conversation must select rows by `message_type`, never by position (`[0]` is often the record).
  Production readers already filter by type; `slo channel follow` shows them labelled, deliberately.
- `ChannelPoller._queue_admission_lock` covers row **selection** only. A settings request is applied after
  the lock is released: model preparation can await I/O, and `/queue` listing and cancel must not wait.
- The applier remembers a value as published only when `apply_settings_request` returned `True`. A request
  superseded during preparation writes nothing, and the next `record_if_changed` publishes the change.
- Desktop senders check idempotency (row already under the client id) **before** liveness and catalog
  guards, so a retry after the session stopped still returns the original receipt.

### Slash commands (113.a.2.6)

- A command row is an **operator's** `prompt` row starting with `/` (`ChannelCommandRunner.is_command`
  looks the sender up; unknown sender = operator). A `/` prompt from an agent or the scheduler is model input.
- `QUEUED_COMMANDS` (`compact`, `model`, `reasoning`, `plugins`) wait for the run slot; every other command is
  immediate and runs beside a turn. Put a command in the set when it takes the session lock or replaces state a
  running turn reads (`/plugins` swaps the registry and dispatcher the tool hooks use).
- The `slash_command` history record is the commit point. A taken command row is held in memory
  (`_command_row_ids_in_flight` + boundary reserve) and accepted only after record and reply are written.
  Recovery: a recorded row is accepted, never re-run (`channel_message_ids_in_history` includes
  `slash_command`); an unrecorded immediate command runs again and does not pause the queue. A crash between a
  `/steer` insert and its record can therefore insert the forced row twice.

### Constraints and known failure modes

- A `"desktop"` lease is read as invalid (absent) by an older Slo: ship both together.
- A closed durable inbox refuses operator prompts: start the host, wait for `ready`, then send.
- One `client_message_id` → at most one prompt row and one run (idempotent resend).
- Helper stdout carries frames only; `sys.stdout` is redirected to stderr on start.
- Main sends no `hostStopped` notice for a stop the desktop requested. The renderer's expected-stop
  marker ends when the stop settles; a marker kept longer hides a later crash of a resumed session.
- Unknown prompts settle by receipt, not only on Reconnect: when history replaces a bubble still
  `sending` or `unknown`, after a `helper_timeout` (one re-query after `RECEIPT_RECHECK_DELAY_MS`), and
  after Reconnect. Only `prompt_not_found` fails a prompt from a receipt; other errors leave it unknown.
- Reconnect runs recovery once: the `connected` status that main publishes runs it, and the Reconnect
  button only asks main to restart the helper.

### Desktop: command progress, settings line, topics, copyText (113.a.2.7)

- `slash_command_started` folds into a `running` command-result entry; the later `slash_command` with the same
  `channelMessageId` finishes that entry in place (no second command line). A record without a start (older owner) keeps the old fold.
- `session_settings_changed` folds into a `settings-line` entry. The chips' pending state ends only when a line carries every
  requested value (`SettingsChangeTracker.acknowledgeSettingsLine`); the receipt poll still ends it otherwise.
- Helper fields `topic_name`, `short_id` and the settings fields are optional on the wire: older helpers decode to null
  (`shortId` falls back to the first 8 characters of the id).
- `copyText({text})` is the only clipboard path: preload envelope, IPC `slo:clipboard:copy`, main validates a string of at most
  `COPY_TEXT_MAX_BYTES` (2 MiB since 113.a.2.10), then `clipboard.writeText`. The renderer never gets clipboard permission.
- Only settings lines from **live** events acknowledge a pending chip; `applyPage` replays history and hands out none
  (an old matching line would end a new request early).
- A `running` command entry in a `stopped` session renders as "/x did not finish": nothing runs without an owner.
- `ChatView` owns two timers (1 s elapsed tick only while a running command is shown; 1.5 s copy feedback); `DesktopApp.dispose` stops them.

### Command start and settings line, owner side (113.a.2.7 T1)

- `slash_command_started` is display-only and **not** a commit point; recovery ignores it. A cancelled command
  (shutdown, `/abort` escalation) still writes a `failed` `slash_command` record, and a cancelled queued command's row
  is accepted (settles as aborted, never re-run). Only a hard kill leaves a start without a record.
- `SessionSettingsApplier` compares and publishes under `_publish_lock`: a poller tick, a command task and a settled
  request can meet the same change; it must produce one `configured` row and one settings line.
- The history store frees its asyncio lock when the caller is cancelled inside `to_thread`; the thread keeps writing.
  Never cancel a metadata or event write: shield it and await it (as `SessionTopicNamer._store_topic` does).

### Session topics (113.a.2.7 T2)

- `topic_name` lives in `session.json` (written by `update_session_metadata`), never in `session_name`; the desktop label is `session_name or topic_name or "Session <short_id>"`.
- `SessionTopicNamer` is scheduled by `ChannelPoller` only after a *completed* run, in its own tracked task, and closed in `stop`. Only interactive owners (`handle_slash_commands=True`: TUI, session host) wire it.
- One-shot model calls go through `Compacter.complete_once` (ChatGPT-backend and `ModelPool` shaping live there); `SloAgentSession.complete_text_once` is the session-level entry. The topic call does not lower reasoning level (no per-call reasoning override exists yet), so its output cap is 1,024 tokens: reasoning tokens count against it.
- A Claude bridge session gets the fallback topic without a model call (a bridge one-shot starts a second native Claude session).
- `SLO_TOPIC_NAMING=off` disables naming; `tests/conftest.py` sets it for every test, and topic tests turn it back on.
- Test doubles: `FauxChatModel` streamed runs pop one `queue` entry plus one `chunk_scripts` entry; a one-shot `ainvoke` pops the next `queue` entry. Script both.

### Provider authentication facts (113.a.2.8, planning — verified in code)

- Sign-in modes: Anthropic = browser PKCE (fixed callback `127.0.0.1:53692/callback`, `state` = PKCE verifier) + API key;
  OpenAI = browser PKCE (fixed `localhost:1455/auth/callback`) + device code + API key; Kimi = API key only;
  OpenRouter = API key only, verified by `OpenRouterAuthenticationService` before it is saved.
- Credentials live only in `CredentialStore` files (`authentication.json` + `.additional-providers.json`, 0700/0600).
  **No OS keychain anywhere in Slo.** Env vars `SLO_<PROVIDER>_API_KEY` win over the store; Anthropic also reads `~/.claude/.credentials.json`.
- **No `slo auth` CLI exists.** The desktop `/auth` notice that points to it is wrong (fixed by 113.a.2.8).
- `DesktopHelper.serve` answers one request at a time and main times requests out after 10 s, so any long
  operation (OAuth wait, OpenRouter verification) must be "start + event frames + short follow-up requests".
- `OAuthFlow` opens the browser itself (`webbrowser.open`); a helper must not (it may run on another machine) —
  inject a declining `webbrowser_open` and let Electron main open the page.

### Provider authentication, as built (113.a.2.8)

- One attempt per helper (`DesktopAuthenticationService`) and one per window in main (`AuthAttemptRegistry`). Main refuses
  a second start itself and sends a cancel after any failed start: a start that timed out in main can still begin in the helper.
- An `authentication_update` event can arrive before the `start_provider_sign_in` response. Main records the attempt before
  the request; the renderer sets its attempt id before the bridge call.
- The browser authorize URL stops in main (`helperContract` splits it off the update). Main opens only `https:`/`http:` pages
  (`isWebPageUrl`); `isExternalLinkUrl` also allows `mailto:` and is for links in chat text.
- The desktop trims whitespace around a pasted API key in `StartProviderSignInPayloadDAO`; the TUI still saves as typed.
- `CredentialResolver.resolve_with_source` raises `ValueError` for a blank `SLO_OPENROUTER_API_KEY` **and** for any malformed
  source (pydantic `ValidationError` is a `ValueError`). Check the provider before reading it as the blank-key case.
- Secret-bearing payload DAOs need `Field(repr=False)` and `hide_input_in_errors=True`; logs carry provider + exception type only.
- The provider dialog rebuilds its step on every update. Unsent text is carried only within the same step and never enters
  `ProviderSignInView`.
- Not done: wave 4 macOS smoke; sign-out; remote-node sign-in (D6).


### Remote nodes over SSH, as built (113.a.2.9)

- A **node** is a machine whose sessions the desktop shows; `local` plus saved SSH nodes (UUID). "Host" stays reserved for
  `slo session-host`. A session's identity is `(nodeId, sessionId)`; renderer maps are keyed by `sessionKeyOf`.
- A remote node is the same helper protocol over `ssh … -- <host> <sloPath> desktop-helper`. No Python change. One helper per node.
- **ssh joins the remote command into one string for the remote shell.** An argv array does not protect the remote side, so
  `sloPath`, host and user are validated by `AddRemoteNodeInputSchema` three times in main: IPC input, `RemoteNodeCatalog.add`,
  and `buildRemoteHelperCommand` (on the stored row, before argv is built). Never build ssh argv from anything else.
- `RemoteNodeConnection` gives every attempt a generation number; exit, probe, poll, stderr and event callbacks of an older
  attempt are ignored. A new attempt is a new `SloHelperProcess`; the local helper is one object that is restarted.
- A follow subscription belongs to one helper process. `FollowRegistry` keeps `{ nodeId, helper }` per subscription and a stop
  is sent only while that helper is still the node's helper.
- `NodeDirectory` forwards only `history` frames of a remote helper. A remote `authentication` frame must never reach the
  local sign-in dialog (it can open a page in main).
- A failed spawn reports `ProcessExit.spawnErrorCode` (`ENOENT`…). For ssh that is `ssh_unavailable`, not retried. Node
  **throws synchronously** for an empty executable, so a blank `SLO_DESKTOP_SSH_PATH` counts as unset.
- `LineProcess` drops stdout lines over `MAX_STDOUT_LINE_CHARS` (2 MiB, matches `MAX_FRAME_BYTES` in `protocol.py`). Raise both together.
- `desktop.db` schema v2 adds `remote_nodes` (unique on lower(host), port, user; max 16). Only SQLite errcode 2067 means duplicate.
- Renderer subscribes to `onNodeStatus` before the first `listNodes`; a status event discards node list reads in flight, and every
  list refresh applies node transitions (a missed event still releases or restarts the follow).
- Sidebar node section: `details.node` + `summary.node-disclosure` + `div.node-header` (holds buttons, so it is not the summary).
  CSS `::details-content` keeps the header visible when collapsed; this relies on Chromium ≥ 131 (Electron 45).
- Known limits: `listSessions` fails as a whole while the local helper is offline (remote rows go stale); remote start, resume,
  stop, hide and sign-in are not supported; real-ssh e2e and the manual `localhost` journey are not run.

### Mermaid diagrams and diff view (113.a.2.10)

- markdown-it emits a fence token for an **unclosed** fence. `fenceKindOf` needs `isClosed`; an open fence is a code card.
  Otherwise each streamed piece draws a partial diagram or rebuilds the diff view.
- `dompurify` is deduped with mermaid (3.5.0, range `^3.5.0`). Mermaid adds global hooks to the default instance, so
  `renderMarkdown` owns a separate one (`createDOMPurify(window)`). Never add chat hooks to the default import.
- Mermaid renders **in the page**. The prod CSP blocks its `<style>` and `style` attributes, so labels are measured in the wrong
  font. `measuringStyles.ts` applies both through CSSOM (constructed stylesheet with unscoped rules dropped; `element.style` for
  attributes inside the measure element) and the renderer measures twice when the CSS changed. Do not loosen the CSP for this.
  CSP violation reports still appear in the console and are harmless.
- Mermaid leaves elements behind after a failure. `suppressErrorRendering: true` stops the error picture, and the renderer's
  own off-screen `.diagram-measure` element is removed in `finally`.
- Mermaid keeps global state: one render at a time (`drawQueue`), 10 s timeout, a new svg id after a timeout.
- Mermaid's SVG has `width="100%"`; as an `<img>` it needs `width`/`height` from the view box or it fills the column.
- Diagram theme follows the app's `data-theme`, not `prefers-color-scheme`.
- A large diagram scaled to the 800 px text column is unreadable. A drawn diagram may grow to the transcript width
  (`.transcript` is a CSS size container), and a click opens `DiagramViewer` (whole window, fit and zoom). Keep both.
- jsdom has no SVG layout: tests shim `SVGElement.prototype.getBBox` and `getComputedTextLength`. jsdom also has no
  constructed stylesheets, so `createMeasuringStyles()` is null there and the CSP path is checked only in Electron.
- The chat column is rebuilt from cached HTML on every change. State the user sets on rendered Markdown (diff Split layout) must
  be kept by key and re-applied after `render` (`restoreDiffLayouts`); sources travel by key (`SourceRegistry`), not as attributes.
- `copyText` cap is 2 MiB (`COPY_TEXT_MAX_BYTES`); every Copy button uses the bridge.

### One desktop helper per node (113.a.2.11)

Why: the SSH retry loop started several `slo desktop-helper` processes on a real server and took it down. An old Slo reads
`desktop-helper` as a workdir, starts a TUI and never answers, and killing the local `ssh -T` does not stop the remote process.

- **Slo side.** The helper takes `flock(LOCK_EX | LOCK_NB)` on `<slo home>/run/desktop-helper.lock` before it builds anything.
  Only the exit of the **process** frees it (not the end of the serve loop), so there is no stale lock. Exit **75** = another
  helper runs; exit **73** = the lock cannot be created. Both write one stderr line and nothing to stdout.
  `slo --desktop-helper-protocol` prints `1` and exits 0; an old Slo rejects the option with exit 2 and starts nothing.
- **One helper per Slo home.** The lock is in the Slo home, so the app must never vary `SLO_HOME` between helpers of one machine.
- macOS trap: asyncio cannot watch `/dev/null` as stdin. Python tests of the helper must pass a closed pipe.
- **Probe first.** `RemoteNodeConnection` runs `ssh … -- <host> <slo> --desktop-helper-protocol` (`CapabilityProbe`, 15 s, then
  SIGTERM and SIGKILL 1 s later) before every helper. Only exit 0 with stdout exactly `1` starts the helper. Other answers are
  `helper_unsupported`, no retry. ssh's own outcomes keep their kinds (255 → `unreachable`, auth, host key, 126/127, timeout).
  Both commands come from `buildRemoteSloCommand`, so the probe passes the same address validation.
- **One child at a time.** `liveChildren` holds every probe and helper that has not reported its exit;
  `startWhenNoChildIsAlive` is the only place a child starts. A retry or connect stops live children and awaits their exit.
- **Cap.** At most `MAX_AUTOMATIC_ATTEMPTS` (5) automatic attempts follow the first one. Only a `connect()` call or a connection
  that held for `STABLE_CONNECTION_MS` (60 s) sets the count back. Do not reset it on a successful connect alone: a helper that
  answers once and then dies would be restarted every 2 s without end.
- **Exit 75 after our own stop.** A helper this connection stopped itself may still hold the lock for a moment. An exit 75
  within `OWN_STOP_GRACE_MS` (10 s) of that helper's exit gets exactly one retry after 3 s, counted toward the cap. Any other 75
  is final. A drop that we did not cause (network) is not covered: the node shows "already running" until the old helper exits.
- Exits 75 and 73 are classified before the "was connected" rule. The local node shows them in its sidebar header (the helper
  banner only says "stopped"); `desktopRuntime` keeps the local helper's stderr tail for the detail line.
- Test traps: the fake ssh records a child only once its script runs, so a probe killed at once is missing from the record.
  Never exec a file the test has just written (spawn fails now and then under parallel workers); use a committed fixture.
- The app holds `app.requestSingleInstanceLock()` (`src/main/singleInstance.ts`) before building anything; a second launch quits and focuses the first window.
- Not done: removing a node then adding the same
  host again within the helper's stop time (new node id, the old helper is still stopping).

### Session hierarchy in the sidebar (113.a.2.12)

> **Superseded in part by 114.a.3.** The sidebar no longer nests sessions: it lists roots with an "N agents"
> badge, and sub-agents open as tabs (see "Sub-agent tabs (114.a.3)"). The wire fields, tolerant parse, forest,
> cut rule, root ordering and project groups below still hold; the collapse state, depth classes and toggle are gone.

- **Wire fields.** `list_sessions` rows carry `parent_session_id` (UUID or null) and `session_role`
  (`primary` | `headless` | `sub_agent`). `helperContract.ts` maps them to `parentSessionId` / `sessionRole`; both are optional
  on the wire (older helper → `null` / `primary`, so the list draws flat) and required in `shared/contract.ts`.
- **Tolerant parse.** Only these two fields are tolerant (zod `.catch`): a non-UUID parent reads as `null`, an unknown role as
  `primary`. One odd session must not fail the whole list of its node. Main logs the field name once per process, never the
  value. Every other field stays strict.
- **Forest** (`sidebar/sessionTree.ts`, pure, one node at a time). A session nests under its parent only when the parent is in
  the same node's list. Parent not listed (also: hidden by the user) → orphan root with a `parent <short id>` tag.
- **Cut rule.** Links are decided newest `updatedAt` first; a link that would close a loop is dropped. So the oldest session of
  a loop becomes the root, with no orphan tag. A self-parent is a root. Every session shows exactly once.
- **Ordering.** Roots keep the order of the list they arrive in. Main decides it (`sortForSidebar`: live, headless, stopped,
  each newest first); the renderer must not re-sort roots. Only siblings under one parent sort by `updatedAt` descending. A
  child follows its parent, so a live sub-agent of a stopped parent sits in the stopped block.
- **Project groups.** A root goes to its own project's group; its whole subtree draws under it, whatever the children's project.
- **Collapse.** State is kept per `nodeId:sessionId` (`sessionKeyOf`) in memory. A *new* selection expands its ancestors once
  (click, restore, notification). The user may then collapse a parent; that row gets `session-row--holds-selection` and the
  toggle's accessible name says it contains the selected session. Do not force ancestors open on every render: the toggle
  would stop working.
- **CSS only.** Indent is a depth class (`session-row--depth-0…5`, capped) and a width-driven `--tree-step`; no inline styles (CSP).
- The node header count stays "every session the node lists", children included.
- **Test trap.** `tests/fixtures/scriptedDesktopBridge.ts` imports the DOM app. A node-environment test (`sessionTree.test.ts`)
  must build its sessions itself; importing that fixture needs `// @vitest-environment jsdom`.

## Desktop sidebar: finished sub-agent filter (113.a.2.12 follow-up)

> **Removed in 114.a.3** with the nested rows: no filter toggle, no `+K hidden`, no default-expansion rule.
> `isSessionInProgress` remains (agent badge dot, aggregate spawn chip).

### Session states

- `availability`: `live` (a TUI or session host owns it), `headless` (a `slo run` process), `stopped` (not running).
- `activity`: `working`, `idle`, `unknown`.
- `sessionRole`: `primary`, `headless`, `sub_agent`. A missing role reads as `primary`.

### In progress (sidebar visibility)

A session is in progress when `availability !== 'stopped' && activity !== 'idle'`. `unknown` counts as in progress, so a session the helper cannot read stays visible. Implemented in `src/renderer/src/sidebar/sessionVisibility.ts` (`isSessionInProgress`).

### Finished sub-agent filter

- Default: every session shows, finished sub-agents included. Nothing disappears on its own.
- **Hide finished sub-agents** (footer, `hideFinishedSubAgents`, default off) turns the filter on. It is the existing `listVisibleSessionForest` filter: a finished sub-agent (`sub_agent` and not in progress) is removed with its own finished descendants. Primary and headless sessions always show.
- The selected session and its ancestors never hide. A finished sub-agent with an in-progress descendant stays as the path to it. Each kept parent shows `+K hidden`.
- The toggle keeps one label and reports state through `aria-pressed` and the `is-on` class. The state lives in `SessionSidebar` for the window's life, like collapse state. It is not persisted.

### Parent expansion (default rule)

- A parent row's disclosure toggle reads `▸ N` (collapsed) or `▾ N` (expanded). N counts the children in the forest as drawn, so it follows the hide filter.
- Default (`isTreeNodeExpandedByDefault`, `sessionVisibility.ts`): expanded when the selection is on its path, or when any descendant at any depth is in progress. Otherwise every descendant is finished and the parent starts collapsed. A stopped parent with stopped children is collapsed.
- A user choice (press the toggle) is kept in `treeExpansionBySessionKey` (keyed by `sessionKeyOf`) for the window's life. A choice overrides the default, including across list refreshes.
- A new selection drops the user's choice for each of its ancestors, so the default expands them. A later user collapse of an ancestor sticks, and that row marks the hidden selection (`session-row--holds-selection`).
- A collapsed parent keeps its row, so every listed session stays reachable by expanding its parents. The regression test is in `tests/sessionSidebar.tree.test.ts` (every session stopped, toggle off).

### Known failure modes

- Test fixtures default to `activity: 'idle'`. An idle child is finished, so its parent starts collapsed. A test that needs a child row visible must pass `activity: 'working'` on that child, or press the parent's toggle first.

## Slo Desktop components (spec family 114)

Source: `Specifications/projects/slo/specifications/114-desktop-components/feature-specification.md`.

### Snippet card and highlighter (114.a.1)

- **Spike S1a: Shiki failed the speed gate, so the slice ships the highlight.js fallback (D12). G1 (colour
  parity with Monaco) is not met.** Measured with Shiki 4.6.0 and its JavaScript regex engine under Electron
  45's V8 (`ELECTRON_RUN_AS_NODE=1 electron script.mjs`): warm 500 lines of real TypeScript ≈ 210 ms (gate 60 ms),
  cold first use ≈ 480 ms (gate 250 ms); 30 lines ≈ 20 ms. `codeToTokensWithThemes` tokenises once **per theme**,
  so two themes double the cost. The Oniguruma engine is ≈ 65 ms but needs WASM (gate G-a5). highlight.js
  `lib/common` is ≈ 5 ms. Slice 4 therefore themes Monaco from the app's highlight.js colours (114.a.4 PR 2), not from Shiki.
- Shiki 4.6.0 API names in the spec are correct (`createHighlighterCore` from `shiki/core`,
  `createJavaScriptRegexEngine` from `shiki/engine/javascript`, `codeToTokensWithThemes` → `variants.light/dark`
  `{ color, fontStyle }`, `@shikijs/langs/<id>`, `@shikijs/themes/light-plus|dark-plus`). Default-foreground
  tokens come back with the theme's foreground colour, not null. Shiki is **not** installed.
- CSP unchanged (`index.html` untouched). `scripts/cspSmoke.mjs` (run `npx electron scripts/cspSmoke.mjs` after
  `npm run build`) loads the built page from `file://`, imports the lazy grammar chunks
  (`highlight.js/lib/languages/{dockerfile,elixir}` split by literal `import()`), draws a folded card with the
  built CSS, and fails on CSP reports, `style=` on a card, or blank rows. Passed. A negative control (an injected
  `<style>`) makes it fail, so its CSP detection works. Electron 45: read `event.message` in `console-message`;
  the positional arguments are deprecated.
- The app itself writes styles through CSSOM (allowed by the CSP), and those show up as `style` attributes in
  the DOM. A "no `style=`" check must be scoped to the elements under test.
- Engine seam: `HighlightEngine` tokens carry a class name (`hljs-keyword`); `tokens.css` colours them through
  theme variables, so output is theme-neutral (D1) and the cache key is language + content. The spec's
  `TokenStyleRegistry`/`styleRuleSink` exist only to turn Shiki paints into classes, so they were not built.
  `highlight.js` stays a dependency and the `.hljs-*` rules stay: snippets use them, and `codeDiff.ts` still
  highlights per line with highlight.js until slice 2 moves diffs onto `CodeHighlighter`.
- The `highlight.js/lib/common` instance is global. Lazy grammars are tracked per adapter, not with
  `hljs.getLanguage`, or a second adapter (tests) would skip its own loader.
- One highlighter per window: `markdownCodeHighlighter` (renderMarkdown.ts). Rendering stays synchronous: a
  closed fence reads `highlightNow`; a miss renders plain with `data-highlight="pending"` and joins the key's
  single run. Measured: a 300-line answer streamed in 40 pieces tokenises each closed block once.
- A card is rebuilt from its own DOM: the code's `textContent` equals the source (each `.code-line` holds its
  own `\n`), and `data-fence-info` keeps the info string. `HighlightRepaint` swaps pending cards on `onFilled`,
  and after every chat rebuild (`ChatView.answerHtml` caches the plain HTML). A swap keeps the toggles but
  resets that card's Copy label, like any rebuild.
- markdown-it's fence content ends in `\n`. A final `\n` ends the last line instead of adding an empty one
  (`splitSourceLines`), and Copy still returns the content with it.
- Chat seams for later slices: clicks go through `ChatActionRegistry` (`chat/actions/*`, one module per area;
  a second registration of one action throws); tool-row bodies through `ToolRowSections`
  (`chat/sections/*`; output 100, error 200; a throwing section is left out and reported).

## Desktop editor, read-only path (114.a.4 PR 1)

The editor reads files of the **viewed session's** worktree on its node: renderer → preload → main
(`registerWorkspaceIpc`, routed by `nodeId`) → that node's helper (`workspace_stat`, `workspace_list`,
`workspace_list_files`, `workspace_read`). PR 1 drew files with a plain `<pre>` engine behind the
`CodeEditorEngine` port; PR 2 replaced it with Monaco behind the same port (section "Monaco engine (PR 2)").

### Spike S1b: Monaco under the CSP (2026-12-04, monaco-editor 0.57.0, Electron 45.5.0, built page from file://)

- Every dynamic style in Monaco goes through `createStyleSheet` (`vs/base/browser/domStylesheets.js`): a `<style>`
  element. Call sites: standaloneThemeService (theme + token colours), editorDom (`RefCountedCssRule`), sash, list,
  table, tree, menu, contextview, selectBoxCustom, quickInputController, inlineSuggestionsView
  (`createStyleSheetFromObservable`). `createCSSRule` / `removeCSSRulesContainingSelector` use `style.sheet?.insertRule`
  / `deleteRule` (quickInputUtils icons, zoneWidget arrow): with a blocked `<style>` these silently do nothing.
- Monaco also renders **inline `style=` attributes** in HTML strings (line numbers `left/width`, `current-line` width,
  cursor/decoration `cdr`/`cldr` positions, indent guides, diff view-zone `top/height/line-height`, `delete-sign`).

| Step | Result |
|---|---|
| 1 strict CSP + `worker-src 'self'` + `font-src 'self'` | Fails: 1 token colour, transparent background; `style-src-elem` and `style-src-attr` violations |
| 2 MutationObserver → constructed sheet | Colours back, but `style-src-attr` stays blocked (15 kinds of positioning attributes) and `insertRule` sites are lost |
| 3 `protocol.handle` page + per-load nonce on every `<style>` | `<style>` violations gone; `style-src-attr` stays: **a nonce never covers style attributes** |
| 4 `'unsafe-inline'` in `style-src` only (pre-approved, D17) | **Taken.** 9 token colours, find and suggest widgets, TS worker, diff computed; zero violations |

Workers built by Vite `?worker` with `worker.format: 'es'` load from `file://` under `worker-src 'self'` (assumption 3
holds); the codicon font loads under `font-src 'self'`. No custom protocol is needed.

**Final production CSP (PR 2 writes it into `src/renderer/index.html` and into `EXPECTED_CSP` of `scripts/cspSmoke.mjs`):**

```text
default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; worker-src 'self'
```

`script-src` stays `'self'`: injected markup still cannot run script. PR 2 put this string into `index.html` and
`EXPECTED_CSP`. `npm run build && npx electron scripts/cspSmoke.mjs` checks the built page loads with the expected CSP
and no violation. With the old `style-src 'self'` the smoke fails with 53 violations (negative control, PR 2).

### Monaco engine (PR 2)

- **`monaco-editor` 0.57.0, pinned exactly** (the spike's version). Shiki and `@shikijs/monaco` are **not** used (S1a).
- **Layout.** `editor/monaco/monacoEngine.ts` (`MonacoEngine`, the port adapter) is in the first chunk and holds no
  Monaco code: `start()` does `import('./monacoSurface')`, so `monacoSurface.ts` and the whole of `monaco-editor`
  (the full `monaco-editor` entry: every Monarch language, lazily split, plus the CSS/HTML/JSON/TS services) are one
  lazy chunk. The chat start pays nothing; the main `index-*.js` chunk contains no Monaco code.
  `MonacoSurface` owns one editor view, one model per document (URI `slo-document:/<documentId>`; the id ends with the
  file path, so the TS worker sees `.tsx`), each document's view state, a `ResizeObserver` on the host calling
  `layout()` (`automaticLayout: false`) and a `MutationObserver` on `data-theme`.
- **Workers.** `monacoWorkers.ts` imports `monaco-editor/editor/editor.worker?worker` and
  `monaco-editor/language/{json,css,html,typescript}/…worker?worker` (the package `exports` map `./*` to
  `./esm/vs/*.js`, so the `esm/vs/` prefix must be left out). `electron.vite.config.ts` sets `renderer.worker.format:
  'es'`. Labels: json; css/scss/less; html/handlebars/razor; typescript/javascript; anything else → editor worker.
- **Bundle (unminified; electron-vite does not minify the renderer).** `monacoSurface-*.js` ≈ 7.8 MB and
  `monacoSurface-*.css` ≈ 248 KB, `codicon-*.ttf` 153 KB; workers: ts 12.9 MB, css 1.8 MB, html 1.2 MB, json 0.84 MB,
  editor 0.56 MB. All load only when the editor first opens (the TS worker only for a TS/JS file).
- **Theme mapping (G1 not met, recorded).** `monacoTheme.ts` defines `slo-dark` (base `vs-dark`) and `slo-light`
  (base `vs`) from the **same CSS variables** the highlight.js classes use in `tokens.css`, read with
  `getComputedStyle` when the theme is (re)applied: comment → `--slo-fg-muted` italic; keyword → `--slo-violet`;
  string/regexp/attribute.value → `--slo-success`; number → `--slo-orange`; type/annotation/metatag → `--slo-accent-2`;
  tag → `--slo-accent`; identifier/variable/delimiter/attribute.name/`string.key.json` → `--slo-fg`; invalid →
  `--slo-error`. Chrome: background/gutter/minimap `--slo-surface`, line numbers `--slo-fg-faint`/`--slo-fg-muted`,
  selection `--app-sel-bg`, current line `--slo-hair-soft`, cursor `--app-sel-marker`. Monaco accepts only `#rrggbb(aa)`,
  so a non-hex variable is left to the base theme. Parity is by token *type*: Monarch and highlight.js tokenise
  differently (e.g. Monarch gives function names no own token, so they stay foreground, where highlight.js colours
  `.hljs-title.function_` with `--slo-accent`).
- **Theme switch.** A `MutationObserver` on `<html data-theme>` re-reads the palette and re-defines and re-sets the
  Monaco theme (themes are global to Monaco). Nothing in the app sets `data-theme` yet; the smoke flips it.
- **Diagnostics.** TS/JS `noSemanticValidation: true`: a single file cannot resolve its imports, so semantic checks
  would mark every import. Syntax errors still show.
- **Language.** `editor/languageName.ts` (`languageNameOf({ path })`) maps extensions and well-known file names to
  Monaco language ids (a `Map`, so `x.constructor` is not a hit); unknown → `null` → `plaintext`.
- **Revealed line.** `revealLine` clamps to the file, moves the cursor, centres the line and marks it with a
  whole-line decoration `.monaco-revealed-line` (`styles/editor.css`).
- **Tests.** Monaco does not run in jsdom (`CSS.escape` is undefined in `StandaloneThemeService`), so jsdom tests use
  `tests/fixtures/fakeCodeEditorEngine.ts` (data attributes: language, read-only, revealed line);
  `desktopApp.editor.test.ts` swaps it in with `vi.mock` of `monacoEngine`. The real engine is proven by the smoke:
  it imports the built `monacoSurface` chunk (adding its CSS `<link>`, which the app gets from Vite's preload helper),
  opens a TS file, and requires ≥ 5 token colours in dark and light, a background change on `data-theme`, and a
  `typescript` marker from the TS worker. The chunk's exports are minified, so the smoke finds `MonacoSurface` and the
  `editor` namespace by shape, not by name.
- **⌘W fixed.** `src/main/appMenu.ts` replaces Electron's default menu (installed in `startDesktop`): same roles,
  but File and Window are spelled out because the `fileMenu`/`windowMenu` roles bind Close Window to CmdOrCtrl+W.
  Close Window is now ⇧⌘W (as in VS Code); ⌘W reaches the page, and the editor panel closes its active tab. With
  focus outside the panel, ⌘W does nothing. `before-input-event` was not used: `preventDefault` there also hides the
  key from the page.

### Confinement rules (`slo/src/utils/worktree_path.py`, one owner)

The worktree is the session's own `session.json` `workdir` (`SessionWorkdirResolver`); the renderer never sends a
folder. `WorktreeConfinement.resolve_inside` applies, in order:

1. Non-empty, ≤ 4,096 characters, no character below U+0020 → else `path_invalid`.
2. No `~` expansion (`~/x` is a relative name).
3. A relative path with a `..` component is refused even when it stays inside → `path_outside_worktree`.
4. Join to the real root, `resolve(strict=False)` (all symlinks followed); the result must be the root or under it →
   else `path_outside_worktree` (covers absolute outside paths and escaping symlinks).
5. Any `.git` component of the resolved relative path → `path_invalid`.
6. Missing (or, for a new file, missing parent) → `file_not_found`.

Refusals log only `desktop_workspace_path_refused` with the code; paths and content are never logged. Error messages
carry no paths; the renderer adds the path to "File not found: {path}" itself (`editor/editorIntent.ts`).

### Wire facts and limits

- `mtime_ns` travels as **decimal text** (`FileStampDAO` serializer): nanoseconds since the epoch (~1.7e18) exceed
  2^53 and main parses frames with `JSON.parse`, which would round an integer before any codec saw it.
- Every operation stays short for the serial helper (10 s timer starts at send): walks stop at 2 s, 2,000 entries,
  15,000 paths or 1.5 MiB of encoded paths (`truncated: true`); reads are 768 KiB chunks; files over 5 MiB are cut;
  a NUL in the first 8 KiB means binary (no bytes sent). The helper hashes the first `min(size, 5 MiB)` bytes and
  reuses the hash while `(mtime_ns, size)` is unchanged (LRU of 8).
- Main (`WorkspaceFileReader`) restarts a read once when chunk versions differ or the sha256 of the joined bytes
  differs from `version.sha256`, then fails with `file_changed`. Invalid UTF-8 → read-only `not_utf8`; a truncated
  file's split last character is dropped, not reported as invalid; a BOM is kept in the text.
- `GitignoreFilter.is_ignored(..., is_directory=True)`: directory-only patterns (`build/`) match only a path with a
  trailing slash. Listing a sub-folder of a worktree **without** `.git` does not see the root's `.gitignore`
  (`load_for` stops at the folder when no repo root exists).
- `WorkspaceSupportBook` is keyed by helper object: a remote reconnect forgets "too old"; the local node keeps one
  helper object across Reconnect, so an updated local Slo is seen again only after an app restart.
- ⌘W: PR 1's gap (the default menu's Close Window took it) is fixed in PR 2 (see "Monaco engine (PR 2)"). ⌘P is free.
- `/code` is a window command (`chat/windowCommands.ts`, table entries may be functions of the argument).

## Diff block and tool-call diffs (114.a.2)

- **Helper.** `tool_call` views carry `tool_file_change` (`ToolFileChangeDAO` in `src/desktop/history/dao.py`): the whole
  edit pairs (stored `oldText`/`newText`, wire `old_text`/`new_text`) or the written content, read with `StrictStr`
  models so a wrong type gives no change rather than a coerced one. Caps count **UTF-8 bytes** of path + texts: 128 KiB
  per change, 384 KiB per page (`ToolFileChangeBudget.omit_changes_over_budget`, called in `_page_after` for reads and
  follow ticks; a smaller later change may still fit). Omissions log `desktop_tool_file_change_omitted` with
  `reason=over_cap|page_budget`, never the path or text. `tool_input_preview` is unchanged. Measured: a window of eight
  120 KiB edits of `"`/`\` characters (worst JSON escaping) stays well under `MAX_FRAME_BYTES`.
- Tools report a refused edit or write as output text starting with `Error` and leave `error_message` empty
  (`edit.py`, `write.py`), so the transcript marks `edit`/`write` results failed on that prefix too (Q7 answered:
  only the text). `write` output does not say whether it created or replaced a file, so the spec's "Replaced the
  file" note cannot be shown; every write is drawn as all added.
- **The preload parses history pages with `HistoryPageSchema`, and zod drops keys a schema does not declare.** A new
  field must be on `HistoryEventViewSchema` itself, not only on the main-side mapping, or it silently never reaches the
  renderer. `toolFileChange` is `.nullable().optional()` there so views built before 114.a.2 (test fixtures) stay valid;
  main always sets it. The wire schema ends `.optional().catch(null)` (D16): an older helper and an unknown future shape
  both become null and the page survives.
- **Renderer model.** Every diff is a `DiffDocument` (`markdown/diff/diffDocument.ts`) from `diffFromUnified` (the old
  `codeDiff.ts` parser, now also reading added/deleted/renamed/binary), `diffFromTexts` (3 lines of context, folded
  unchanged runs as `foldedBefore` per hunk plus `foldedAfter` per file, CRLF-only change → `line_endings_changed`) or
  `diffFromToolChange` (one hunk per edit pair headed `edit i of n` with blank numbers; a write is all added from 1).
  Additions to the spec's model: `note` line kind (`\ No newline`), `DiffFile.foldedAfter`, `DiffTruncation.totalLines`,
  `DiffDocument.sourceText` (Copy of a fence returns the original text).
- **Colouring** (`diffColouring.ts`) tokenises whole blocks through `CodeHighlighter` (highlight.js since S1a) and splits
  by line: whole old/new text when known, else each hunk's old side (context + removed) and new side (context +
  added); context lines take the new side. Tokens are used only when they spell the line exactly. One diff reads at
  most 120 blocks: the highlight cache holds 400, and a diff needing more would evict its own blocks and loop on
  repaints. A block over the highlighter limit (2,000 lines) colours only its first lines. Word marks are character
  ranges over the line; the renderer splits tokens at mark edges (`splitTokensAt`), so a mark wraps coloured spans.
- **One layout in the DOM.** `renderDiffHtml` draws one layout per file. Measured on a 4,800-line coloured diff:
  1.08 MB of HTML (113.a.2.10: 2.4 MB). jsdom: parse ≈ 4 ms, render ≈ 10–15 ms; the rest of a `renderMarkdown` call
  (≈ 0.9 s in jsdom) is DOMPurify, which is far faster in Chromium but was not measured there.
- **Cards** carry `data-diff-key` (cyrb53 of the whole input, 16 hex) and `data-diff-view` (a key of the view). The
  window has one `DiffDocumentRegistry` (60 documents, plus up to 4 coloured HTML strings each) and one
  `DiffViewStateStore` (per diff: layout per file, expanded regions, collapsed files, Show all). `DiffCardController`
  (one per `ChatView`) re-renders one card for every action, repaints pending cards on `onFilled` (batched per
  microtask, only cards waiting for that key), and `restore()` after each chat rebuild redraws cards whose view key is
  stale or whose colours have arrived. A cached, coloured rebuild is a lookup (< 15 ms asserted, ≈ 0 ms measured).
  A repaint resets that card's Copy label, like any rebuild (tests wait for `settled()` before clicking Copy).
- Layout stays **per file** (113.a.2.10 A6 kept), not per card as §4.4 says; the global default
  (`localStorage['slo.diff.layout']`) is written on every switch and read once at start, so it changes only diffs
  opened after the next start.
- Diff HTML is sanitized by the diff module's own DOMPurify instance (no hooks; no links in diff HTML) before it is
  cached, so tool rows and controller redraws insert sanitized HTML; a fence is sanitized again with its answer.
- **Tool rows.** `fileChangeDiff` section, order 50 (before output 100 and error 200). Folded after 40 rows with the
  snippet card's `codecard__more` button (`.diff-rows > tr:nth-child(n + 41)`; hunk heading rows count). A failed row
  shows "Not applied" above the diff; the tool's error text follows in the output/error sections. No change for an
  `edit`/`write` whose preview is cut at 2,000 characters → "Change too large to show here."; a shorter preview means
  an older helper and the row is as before.
- Ownership edits outside the slice's list: `chatView.ts` (controller wiring replaces `restoreDiffLayouts`; the tool
  sections get the view's highlighter) and `toolRowSections.ts` (registers the section; takes `{ highlighter }`).

## Sub-agent tabs (114.a.3)

- **Selected root vs viewed tab.** `DesktopApp.selectedSession` is always a root (sidebar highlight, saved
  preference, prompts, Stop, settings chips). The viewed tab is `viewedSession()`: the root's entry in
  `activeTabByRootKey`, falling back to Main. Transcript, chat header, `/clear`, spawn chips and follow notices
  use the viewed tab. `resolveSelection` turns any ref (row, saved child id from an older build, chip) into
  root + tab. Later slices that act on "the open session" (slice 4 `editorWiring`, slice 6 `openInEditor`)
  must use `viewedSession()`, because a child may run in another `cwd`.
- **Follows.** `SessionFollowManager` is the only owner of follows; `desktopApp` never calls
  `followSessionHistory` itself. After a list refresh, a tab change, a read and a reconnect the app runs
  `reconcileFollows()`: `planTabFollows` (active, Main, running newest first, other live tabs; stopped tabs
  — `stopped`/`done`/`failed` — never in the background) under `budgetFor({ nodeId })` (6), then
  `reconcile` (all stops before any start, version guard per follow). A tab whose first read is in flight is
  left out of the plan, so its follow starts after the read with the page's revision (113.a.2.1 §5.5).
  `too_many_subscriptions` lowers that node's budget by one (floor 1) and the app replans at once; the budget
  resets on `releaseNode` (node or local helper drop). A follow that fails or is ended by the helper is
  *halted*: no automatic retry until the user opens that tab again (`retry`) or the node reconnects.
  All of this is subscriptions on the node's **one** helper; nothing here can start a helper process.
- **Helper tick skip (D15).** `FilesystemSessionHistoryStore.observation_stamp` = `dev:ino:size:mtime_ns` of
  `events.jsonl` from no-follow `os.stat` (None when missing). `SessionHistoryReader.follow` stamps before each
  read and skips the tick when the stamp equals the last *usable* read's (an `unavailable` window keeps the old
  stamp, so the next tick reads again). A missing file is never read. `window_reads` counts follow reads.
  Consequence: a permission change on an unchanged file is noticed only when the file next changes (the reader
  test that simulated it now appends first).
- **Status and unread.** `done`/`failed` need the transcript's last turn; a stopped tab never opened stays
  `stopped` (D8). Unread compares the transcript sequence while followed, else the list `updatedAt` (first list
  value is the baseline). Background follows start at sequence 0 without a read, so a running child that already
  has output shows the dot until opened.
- **Tab order** is first-seen per root (`TabOrderBook`); a first batch is offered oldest `updatedAt` first per
  parent. Siblings with equal `updatedAt` have no defined first order: tests must give distinct times.
- **Spawn chips** come from the tool-row seam (`spawnChipsSection`, order 50). They live in the row body, so a
  collapsed tool row hides them until opened (the row summary belongs to slice 1). Chips per row are computed
  once per chat render (`spawnChipsByRowKey`), finished rows claiming their children before a later running row
  counts the aggregate. `model_dump_json` writes `"session_id":"…"` without spaces; the scan regex allows both.
- **Composer.** `composerAvailabilityFor({ isSubAgentTab })` returns the sub-agent note first, with
  `actionLabel: 'Back to Main'`; `Composer` shows `.composer-foot__action` only while disabled with an action.
  Resume and Stop hide via `ChatActionsState.isSubAgentTab`; chips get the same note as their read-only reason.
  Drafts and settings lines are taken only while Main is viewed.
- **Sidebar.** `listSidebarRoots` (forest per node; orphans are roots with the `parent <id>` tag; badge counts
  every descendant on the same node). The badge is a sibling `<button data-control="open-agents">`, never inside
  the row button.
- **Measured (jsdom, this machine).** Tab strip for 50 tabs: median 3.3 ms (cold 9.8 ms). Tab switch to a
  followed tab with 500 events: 15–19 ms warm, 55 ms on the first render of that transcript (Markdown cache cold).
- **Test fixture.** `scriptedDesktopBridge` now has `script.followSessionHistory` (delay or refuse a follow),
  `script.historyEvents` (per-session read pages), `emitFollowUpdateTo`, `openFollowSessionIds` and `followLog`.

## Editing, conflicts and reload (114.a.5)

- **No blind overwrite (D13), checked on the helper by hash.** `workspace_write` takes `version_matches` (+ the version
  it replaces) or `must_not_exist`; any other precondition is `invalid_request`. `version_matches` hashes at most
  `EDIT_MAX_BYTES + 1` bytes of the target and compares sha256; the stamp is never trusted (a test forces an equal
  `(mtime_ns, size)` with `os.utime` over different bytes and gets `file_changed`). The check runs again inside
  `atomic_write.write_text_atomically` right before `os.replace` (temp `.slo-save-*` in the same folder, fchmod to the
  target's mode or 0o644, fsync, replace onto the **resolved** path so a symlink survives, folder fsync best effort;
  any `BaseException` unlinks the temp). Accepted race: an agent write between that re-check and `os.replace` is lost
  (microseconds, no cross-process lock); a later one is seen by the next poll.
- **`WorkspaceWritePayloadDAO` lives in `workspace/dao.py`, not `protocol.py`**: it carries `FileVersionDAO`, and
  `dao.py` already imports `protocol` (cycle). The helper imports it from there. `file_changed`, `file_too_large` and
  `file_read_only` are now in both `DesktopErrorCode` lists. After a write the helper stores the written version in its
  hash cache, so a same-stamp read never reports the old hash.
- **A timed-out save is never resent.** `WorkspaceWriteVerifier` (main) sends once; on `helper_timeout` it reads the
  file once with `WorkspaceFileReader` (queued behind the write on the serial helper): same sha256 as the sent bytes →
  success with that version; anything else, including a failed read → `file_changed`, which the renderer shows as a
  conflict. Main refuses text over 1 MiB (UTF-8 bytes) and a `version_matches` without its version before any helper.
- **State machine.** `EditorDocument` (pure) owns clean / dirty / saving / conflict(diskVersion | 'deleted') / failed.
  Dirty follows the engine's **content version** (Monaco `getAlternativeVersionId`, which returns to the earlier number
  after undo), not text comparison. A save records the content version whose text it sent, so typing during a save
  ends dirty. ⌘S does nothing on read-only, clean, saving or conflicted documents, or on a disconnected node.
  `file_changed` (or `file_not_found` for a `version_matches` save) reads the disk once: the conflict keeps that file,
  so Reload applies it without another read (a newer change is picked up by the next poll).
- **Polling (`WorkspaceChangeWatcher`).** Every 5 s while the panel is open and the window focused (tracked by
  focus/blur events, initial `document.hasFocus()`), and once on window focus; never two checks at once. Only the
  **shown** worktree is checked. One `workspace_stat` of up to 32 non-saving documents; each answer is checked against
  the document's version at send time (stale answers dropped). A changed stamp reads the file: equal bytes only adopt
  the new stamp (a touch, or the agent reverting, which also clears a conflict); clean → `replaceText` with
  `mapLineAcrossEdit`; anything else → conflict. A read that lands after the user typed is a conflict, never a replace.
  A missing file → the deleted banner; Keep buffer makes the next save `must_not_exist`.
- **Engine port additions** (`codeEditorEngine.ts`): `setReadOnly`, `readText`, `contentVersion`,
  `replaceText({ documentId, text, mapLine })` (one `pushEditOperations` full-range edit between stack elements, so
  ⌘Z brings the old text back; caret set to the mapped line and `revealLineInCenterIfOutsideViewport`; a hidden
  document gets the mapped caret in its saved view state), `onDidChangeContent`, `onSaveRequested` (Monaco
  `addAction` with CtrlCmd+S, id `slo.save`). Listener sets live on `MonacoEngine`, so the controller subscribes
  before Monaco loads. `replaceText` fires a content change; the workspace marks the document reloaded right after,
  synchronously. The CSP smoke proves replace + undo + content-version return in real Monaco.
- **UI.** `ConflictBanner` draws all one-line notices of the active file, by precedence: pending question
  (discard-before-Reload, Save/Discard/Cancel-before-close), deleted, conflict, disconnected note, failed save,
  read-only reason. Compare is hidden unless `EditorPanel` gets `onCompare` (slice 6 hook). Tabs: `.file-tab__dirty`
  dot and `data-status`. ⌘S on the panel saves the active file; inside Monaco the editor action handles it (a double
  trigger is harmless: a saving document refuses a second save).
- **Connectivity.** `DesktopApp` passes `isNodeConnected` (= `canFollowOn`) and calls `editor.nodeConnectivityChanged()`
  on node and helper status; a disconnected worktree keeps text, shows the note, disables Save/Overwrite, skips polls.
- **Test fixtures.** The scripted bridge derives a file's version from its text (`scriptedVersionOf`), so assigning
  `script.workspaceFiles[path]` is an agent edit visible to stat; its `writeWorkspaceFile` honours the precondition.
  `FakeCodeEditorEngine` has `typeText`, `undo`, `requestSave`, `data-caret-line` and `FakeCodeEditorEngine.latest`.

## Open in editor everywhere and the diff editor (114.a.6)

- **HEAD text (helper).** `workspace_head_text` (`src/desktop/workspace/head_text.py`): the path is confined with
  `must_exist=False` (a file deleted on disk still has a HEAD version; a folder is `not_a_file`), then
  `git show --no-ext-diff --no-textconv HEAD:./<relative>` runs with `cwd` = the confinement's resolved root, argv list,
  `stdin=DEVNULL`, `LC_ALL=C` (git's messages are matched as text), 3 s timeout. Assumption 9 holds: `./` resolves
  against `cwd`, so a workdir below the repository root reads its own file (tested). Absent from HEAD / unborn HEAD →
  `exists_in_head=false`; git missing (`OSError`) or "not a git repository" → `reason=not_a_repository`; > 1 MiB →
  `over_limit`; NUL in the first 8 KiB → `is_binary`. A timeout or any other git failure is `internal_error` with a
  fixed message (git's stderr can name paths). Logs `desktop_workspace_head_text` with `session_id` and
  `exists_in_head` only. Main decodes the base64 to text (U+FFFD for invalid UTF-8) before the renderer sees it.
- Known limit: `subprocess.run` captures the whole blob before the 1 MiB check, so a huge HEAD file is read into the
  helper's memory once (bounded by the 3 s timeout).
- **Diff view.** Engine port `showDiff({ original, modified, layout })` and `setWordWrap`. `MonacoSurface` keeps the code
  editor and a lazily made read-only diff editor as two panes of the same host (one shown at a time; models replaced
  per diff with `slo-diff:/<n>/<label>` URIs; `useInlineViewWhenSpaceIsLimited: false` so only the Inline toggle
  changes the layout). The panes size themselves through CSSOM (`width/height: 100%`), not app CSS: the CSP smoke mounts
  the surface in a bare element and caught a one-line editor when they were sized by `editor.css`.
- `EditorWorkspace` owns the shown diff (`showDiffAgainstHead`, `shownDiff`, `switchDiffLayout`, `closeDiff`); activating
  or closing the active tab closes it, `showActive` redraws it after a worktree switch. The right side is the open tab's
  buffer when the file is open, else the disk text; a deleted file still in HEAD is an empty "Deleted" side. No repository,
  over-limit or binary HEAD → the file opens with a note (`OpenInEditorOutcome` `opened` gained an optional `note`).
- **Compare** is `resolveConflict({ choice: 'compare' })`: disk text of the conflict (left, "On disk") beside a snapshot
  of the buffer (right, "Your changes"); the banner stays; Reload/Overwrite/Keep buffer close it.
- **Entry points.** One chat action `open-in-editor` (`chat/actions/editorActions.ts`) reads `data-path`, `data-line`,
  `data-mode`; it calls `preventDefault` (the tool row's Open sits in `<summary>`). The chat shows only refusals and
  fallback notes; `/code` keeps its success notice. Snippet "Open in editor ↗" (fence start line), diff header "Open file"
  / "Open diff in editor" (diff only for a deleted file), tool row "Open" for `edit`/`write`/`read` (path from
  `toolFileChange.path`, else the `"path"` of the input preview, also when it is cut), and file links (`fileLinks.ts`:
  markdown-it `code_inline`, whole span only, relative paths only, known extensions = `CODE_FILE_EXTENSIONS` of
  `diffDocument.ts` plus json/md/txt/lock/toml/yml/yaml/cfg/ini/env).
- **Eligibility and caches.** `isPathLikelyInside` (lexical) decides only whether a button shows. Because the answer
  depends on the viewed worktree, the worktree is part of every rendered-HTML cache key: `ChatView`'s answer cache keys
  `worktree\0source`, `viewKeyOf` includes it (so `DiffCardController.restore` redraws cards drawn for another worktree),
  and `HighlightRepaint` redraws snippet cards with it. `renderMarkdown`, `renderCodeDiff`, `renderDiffCardHtml` and
  `renderCodeSnippetHtml` take `worktreePath` (default null = no buttons).
- **Tool-row seam.** `ToolRowSection.placement` (`'header' | 'body'`, default body); `ToolRowSections.buildHeader` adds
  nodes to the summary line. `openFile` is the first header section (order 10).
- **Edit-row context.** "Show context" (applied `edit` rows with an eligible path) reads the disk text once through
  `EditorController.readFileText` (viewed session's worktree). `locateEditsInFile` needs every `newText` exactly once and
  non-overlapping, never locates an empty `newText`, reverses from the end, and checks each `oldText` at its shifted offset;
  CRLF in the file is read as LF (the edit tool reads with universal newlines). The result lives in the window's
  `EditContextBook` (`chatEditContexts`, 200 rows, keyed by tool call id), so it survives rebuilds; the row then draws a
  `diffFromTexts` card (origin `tool_edit`, so the 40-line fold stays) or the "not available" note.
- **Event-driven reload (S6-0).** `ChatTranscript.takeChangedFilePaths()` hands out, once, the paths of live applied
  `edit`/`write` results (tool_call path matched by `toolCallId`; refused results and `applyPage` replays name nothing).
  `DesktopApp.applyFollowUpdate` passes them to `EditorWiring.agentChangedFiles({ session })`, which asks the watcher's
  `checkAfterChange` when the panel shows that session's worktree. It ignores window focus and queues one more check
  behind a running one (whose stat may predate the change).
- **Fixed on the way:** `EditorWiring` was bound to `selectedSession` (the root), not `viewedSession()`; a sub-agent tab
  with its own cwd would have opened the root's file (D9).
- Test fixtures: scripted bridge `script.headFiles` (+ `readWorkspaceHeadText`); `FakeCodeEditorEngine` draws the diff as
  `.fake-diff` with `data-layout`, `data-original-label`, `data-modified-label`, `pre[data-side]`.

## Diff, snippet and tab UI gaps (114.b.D)

Spec: `/private/tmp/slo114/specs/D-diff-snippet-tabs.md` (audit table of every expectation in `code-diff.md`,
`code-snippet.md`, `sub-agent-view.md` and design §1–3).

- **Diff layout default is live.** `DiffViewState.layout` is the layout a diff opened in, pinned the first time
  `DiffViewStateStore.stateFor` sees it (the store now saves the default state). A switch sets the per-file choice
  and the store's default at once (and in `localStorage`). So a switch redraws only its own card, diffs drawn earlier
  keep their layout, and diffs first drawn later open in the new one. `renderDiffHtml` and `viewKeyOf` no longer take
  a `layout` option: the view state carries it. Tests that switch the window-wide store must switch back, or later
  tests open in split.
- **File header** (design §3): fold, path, `+N −M`, a `Unified | Split` segment (`data-action="diff-layout"` +
  `data-layout`, the shown one `aria-pressed`; `DiffCardController.switchLayout`), Copy, Open file, Open diff in
  editor. Copy in a file section copies that file (`toUnifiedFileText`; a one-file document still returns the fence's
  own text). The card's top bar ("Copy all") is drawn only for two or more files.
- **Fences:** a file whose every removed run comes back unchanged right after (CR already dropped) gets
  `line_endings_changed`; a line moved to another hunk is two runs, so it is a real change. A ```diff fence with a
  `diff --git` header but no `+`/`-` line (binary or rename only) is now a diff, not a code card (`looksLikeDiff`).
- **Tool rows:** an `edit`/`write` row with a structured change shows its path in the summary, not the JSON preview.
- **Tabs:** "All N ▾" when the root has more than 8 tabs in all (`TAB_OVERFLOW_LIMIT`), not per row. Row two starts
  with the group's own "overview" tab (`SessionTabRows.groupOverview`) unless a breadcrumb names row two's parent;
  it repeats the group's session id, so a lookup by `data-session-id` finds the row-one tab first.
- **Spawn chips** are a `placement: 'header'` section: they show on a folded row. Text "role · label · status →"
  (`SpawnChip.role` from the list; the aggregate and not-listed chips have none). `open-session-tab` calls
  `preventDefault`, as `open-in-editor` does, because a click in `<summary>` would also fold the row.
- **Snippets:** Lines and Wrap carry `aria-pressed`; `copySnippetViewState` (snippetViewState owns it) gives a
  repainted card the old card's attributes and pressed states.
- Not built: Shiki/VS Code parity (D12), an HCL/Terraform grammar (highlight.js has none), and the "Replaced the
  file" note for `write` (the tool output does not say create vs replace).

## Markdown prompts, slash autocomplete and the command menu (114.b.P)

Source: `114-desktop-components/primary.md`; spec section `114.b.P` (P-primary.md).

- **The command list comes from each node's helper** (`list_slash_commands`, `src/desktop/commands/`), read from
  `build_default_registry()`. The TUI registry stays the one source of truth, and a remote node lists what its own Slo
  runs. Plugin commands are **not** listed: they register inside a running session, which the helper never runs; typed,
  they still work (113.a.2.6). An older helper answers `unknown_operation`: autocomplete then offers nothing and the
  menu says "Could not load commands"; the renderer retries on the next ask (a failed load is not cached).
- `SlashCommandSpecDAO.argument_choices` holds whole argument strings (`tree` formats, `schedules disabled`,
  `plugins trust|reload`, `preferences clear`, `model refresh`, `workflows tui show|tui dismiss`, `queue resume|cancel all`).
  Session-dependent choices are added in the renderer: signed-in models after `/model`, the selected session's model
  levels (pending model first) after `/reasoning` — the same lists the chips use. The TUI suggestion engine does not read
  `argument_choices` yet.
- `DesktopHelper` takes the catalog as an **optional** keyword (default: shipped registry), so the CLI and the test
  construction sites did not change.
- **Enter semantics** (`slashCompletion.ts`): Tab always accepts; Enter accepts the highlighted row unless the draft is
  already a whole line (`isDraftComplete`: a command name, an empty argument, or a whole choice) and the user has not
  moved the highlight. So `/compact`↵ and `/tree`↵ send, `/tr`↵ completes. Rows equal to the draft are dropped, so a
  finished line hides the popup. Escape closes it until the draft changes.
- **Command menu** (`/` button in the composer bar): `/model` and `/reasoning` open the existing chip menus
  (`SettingsChips.open({ name })` returns false when the chip cannot open, e.g. reasoning on a stopped session; the menu
  then drafts `/reasoning `). Commands with choices show the bare command plus each choice; `none` commands send at once;
  free-text commands are drafted. Menu sends go through `Composer.submitText` → `onSubmit` → `submitPrompt`, so window
  commands stay local, and they leave the user's draft untouched.
- **User bubble Markdown**: `renderMarkdown({ keepLineBreaks: true })` (markdown-it `breaks: true`, second instance, same
  rules and DOMPurify). `ChatView.answerHtml` keys its cache by worktree, mode and source, and trims the HTML — existing
  tests compare the bubble's `textContent` with the prompt text exactly. `.bubble.md` resets `white-space: pre-wrap`.
- Test fixture: `pressEnterWithDraft` sets the value **without** an `input` event, so it never opens the autocomplete;
  tests of the autocomplete must dispatch `input`. The scripted bridge serves `SCRIPTED_SLASH_COMMANDS` (one command per
  menu action) through `script.listSlashCommands`.
- Known limits: no arrow-key navigation inside the command menu (Tab moves between its buttons); `/model refresh` is
  reachable by typing only (the menu's `/model` opens the chip); no Electron visual check was run for the popup layout.

### 114.b.E — Editor gaps: git status, Changes list, header branch, status bar

- **Audit result.** Missing against `code-editor.md` §2 and design §4: the Changes list (working tree vs HEAD), the
  explorer `M` markers, the header's worktree path and branch (only the folder name was shown), and the status bar.
  Everything else (resize/maximise/close, tabs, ⌘P/⌘S/⌘W, find, ⌃G, minimap, wrap, conflict banner, read-only notices,
  `.gitignore`) was built. Paths outside the worktree stay refused (D7), not read-only. Spec: `/private/tmp/slo114/specs/E-editor.md`.
- **`workspace_git_status` (helper, `workspace/git_status.py`).** Two git commands in the confinement's resolved root:
  `git rev-parse --show-prefix` (1 s) and `git status --porcelain=v1 -z --branch --untracked-files=all --no-renames -- .`
  (2 s); together they equal `WORKSPACE_OPERATION_BUDGET_SECONDS` (D14). **Porcelain paths are relative to the
  repository root, not to `cwd`** (unlike `git show HEAD:./x`), so the prefix is cut and any path outside it or with a
  `.git` part is dropped. `-z` paths are never quoted. Kinds: `??` untracked, a `D` in either column deleted, `A` in the
  index added, else modified (conflicts included). Branch from the `## ` header (`No commits yet on X` / `Initial commit
  on X` = unborn; `HEAD (no branch)` = detached → null). At most 2,000 changes or 1.5 MiB of path bytes, then
  `truncated`. No git / no repository → `is_repository=false`; a timeout or other failure → `internal_error` with a fixed
  message. `NOT_A_REPOSITORY_MARKER` is now public in `head_text.py` (one owner of git's message).
- **When the renderer reads it.** `EditorWorkspace.refreshGitStatus` (never rejects; a failed read keeps the last answer):
  when the controller brings a worktree into view (not on every file open), on Refresh, after a successful save, after
  a live agent `edit`/`write` in the shown worktree, when the Changes tab opens, and from the 5 s disk poll only when the
  last answer is ≥ 15 s old (`GIT_STATUS_MAX_AGE_MS`), so polling asks the serial helper for `git status` at most every
  15 s. A refresh asked while a read is in flight queues **one** read behind it (that read may predate the save).
- **UI.** Header `path · branch` (`· detached HEAD`; path alone without git). Explorer rows of changed files carry
  `data-change` and a letter (`changeMarker.ts` is the one letter table). The Files / Changes switch appears only for a
  repository and only when the panel has `onOpenDiff`; a Changes row opens `showDiffAgainstHead` through
  `EditorController.openFromPanel({ mode: 'diff' })`. Deleted files show only in the Changes list.
- **Status bar.** `CodeEditorEngine.onDidMoveCaret?` is **optional** (Track S engines still fit); `MonacoSurface`
  reports on `onDidChangeCursorPosition` (which `setModel` also fires) and after `showDocument`, with indentation from
  `model.getOptions()` (`insertSpaces`, `tabSize`, detected by Monaco). The CSP smoke checks line 4, column 1, spaces of
  2 on its sample. EOL comes from the helper's `lineEnding` kept on `EditorDocument` (`OpenDocument.lineEnding?`);
  encoding is UTF-8 unless the file is binary or not UTF-8; `languageLabelOf` names every id of the extension table.
- **Not verified by a test:** Monaco's own keys (⌘F, ⌥⌘F, ⌃G, multi-cursor) under Electron's `editMenu` role; they are
  Monaco defaults and the panel intercepts only ⌘P/⌘S/⌘W.
- Test fixtures: scripted bridge `script.gitBranch` (null = no git, the default) makes `readWorkspaceGitStatus` derive
  changes from `workspaceFiles` against `headFiles`; `FakeCodeEditorEngine.moveCaret` and caret reports on show/reveal.

## Settings tab: saved Slo settings and user skills (114.b.S)

Spec section: `/private/tmp/slo114/specs/S-settings.md` (to be merged into the 114 spec).

- **Where settings persist.** `~/.slo/settings.json` on the node (`SLO_SETTINGS_FILE` overrides; never under `$SLO_HOME`,
  because `SLO_HOME` is itself a setting). JSON `{"format": 1, "values": {...}}`, mode 0600, written only by the
  desktop helper (`SloSettingsService`) through `write_text_atomically`, against the sha256 revision the page read
  (re-checked right before `os.replace`; mismatch → `file_changed`).
- **How Slo processes see them.** `config.cfg` calls `apply_saved_settings(environ=os.environ)` before it reads any
  variable; `src/cli/__init__.py` imports `config.cfg` first. Precedence: **process environment > saved file > default.**
  The file never overrides an explicit export (tests, the scheduler worker and sub-agent launchers pass deliberate
  values such as a temporary `SLO_HOME`). `cfg.SAVED_SETTINGS.applied_names` says which names came from the file; the
  page shows every other set name as "Set by the environment of Slo on {node}".
- **Known gap: installer shells.** `~/.slo/shell/environment.sh` exports `SLO_HOME`, `SLO_SKILLS_DIR`, `SLO_KB_DIR`
  defaults in login shells, so a TUI started from such a shell keeps those three from the shell; saved values apply to
  Finder-launched desktops, ssh helpers and anything started without them. Fix needs `install.sh` to source the saved
  file before its defaults (not done).
- **Catalog has one owner:** `config/settings_catalog.py` (stdlib, like `cfg.py`): which `SLO_*` names are settings,
  their kind (`path` absolute, `text`, `secret`, `integer`, `number` > 0, `flag` 0/1, `choice`) and validation. The
  loader applies only catalog names with valid values (a hand-edited file cannot set `PATH`; a bad value never breaks
  start). Per-process names (session, parent, capture, channel ids) are deliberately absent.
- **Secrets.** Reads carry `saved_value`/`environment_value` = null for `secret` rows; only `slo_settings_reveal`
  (the Show button) returns a saved value. DAOs use `repr=False` + `hide_input_in_errors`; validation messages name the
  label, never the value; logs carry setting names only (`desktop_slo_settings_saved count=… names=…`).
- **User skills.** Folder = `cfg.resolve_user_skills_dir()` (call time: `SLO_USER_SKILLS_DIR`, else
  `$SLO_HOME/user_skills`), created on first use. A skill is `<slug>/SKILL.md`; the list parses front matter with
  `SkillsLoader.extract_frontmatter` (made public, one rule). Create writes the `create-user-skill` template with
  `yaml.safe_dump` front matter, `must_not_exist`; an existing slug → `user_skill_exists` (new code, both lists).
- **Editor reuse, no fork.** The skill editor's file operations (`user_skills_{stat,list_directory,list_files,read,write}`)
  run a second `WorkspaceFileService(workdirs=UserSkillsFolder())`; `WorkdirSource` (Protocol in `session_workdir.py`)
  is the port. Their payload DAOs subclass the workspace ones with `session_id: Literal["user_skills"]` defaulted and
  absent on the wire (another value → `invalid_request`), so refusal logs read `session_id=user_skills`. Main reuses
  `createWorkspaceFileReader` / `createWorkspaceWriteVerifier`; the renderer's `SkillEditor` is `EditorPanel` +
  `EditorWorkspace` + its own `MonacoEngine` over `UserSkillSource` (the 114 §6.9 `FileSource`). A second Monaco
  surface in the window is fine (themes are global). `path_outside_worktree` keeps its worktree wording for skills.
- **Renderer.** `SettingsView` is a full-window page (`.settings-view`, z-index 80) mounted once by `DesktopApp`;
  the sidebar footer's `data-control="settings"` opens it (the User skills button is gone: see "Settings navigation"). One status line (`.settings-status`) for both
  sections. Older helpers answer `unknown_operation` → "The Slo on {node} is too old for settings…". The node picker
  lists the local node plus connected remote nodes, re-read on every open.
- **Test traps.** A node-environment test must not import `tests/fixtures/scriptedDesktopBridge.ts` (it imports the DOM
  app); build rows locally. markdown-it runs with `html: false`, so raw HTML in a skill is shown as text: assert "no
  element", not "no substring". `tests/desktop/test_desktop_helper_settings_journey.py` proves persistence by starting a
  fresh interpreter with the test's `HOME` and reading `config.cfg.SLO_KB_DIR`.
- **Not done:** deleting or renaming skills; user workflows; restarting the node's helper after a `SLO_HOME` change
  (the page says new processes use it). The request's "Tabs for Slo.md" and "Sidebar renders all sessions" parts are
  done in 114.b.S2 (below).

## SLO.md tabs and the 40-day sidebar (114.b.S2)

Spec section: `/private/tmp/slo114/specs/S2-slo-md-and-sidebar.md` (to be merged into the 114 spec).

- **Which files Slo reads as the user's own instructions.** `ProjectContextDiscovery.global_folder()` = `Path.home()/.slo`
  (HOME, not `SLO_HOME`, like `settings.json`) is the one owner. Order in `<project_context>`: global tier (first
  non-blank of `SLO.md`, `AGENTS.md`, `CLAUDE.md`, `docs/RESEARCH.md` in `~/.slo`) → project tier (cwd walk) →
  workspace folders → **`~/.slo/ALWAYS_FOLLOW.md`** (tier `always_follow`, new, last so it is the final word). Every
  agent, sub-agents included, builds this at agent construction (`agent.py:244`), so a saved file reaches new sessions;
  a running session keeps the prompt it was built with.
- **Blank global files count as absent** (since 114.b.S2). The tabs create a missing file empty on Edit
  (`must_not_exist`), and an empty `~/.slo/SLO.md` must not shadow `~/.slo/AGENTS.md`. A non-blank SLO.md still shadows
  AGENTS.md/CLAUDE.md there (old rule); the SLO.md tab's caption says so.
- **No project SLO.md tab.** The project file is versioned in the repo and the session editor already opens it with git
  status and conflict checks; a second route would be a second owner.
- **Helper:** `slo_instructions_list|stat|read|write`. stat/read/write are a third `WorkspaceFileService`, over
  `SloInstructionsFolder` (`WorkdirSource`, creates `~/.slo` 0o700). The allow-list is the payload type:
  `SloInstructionFileName` = `str` constrained by a pattern built from the loader's two constants, so `settings.json`
  (secrets), `AGENTS.md`, `../x` fail as `invalid_request` before any file access. A `Literal` override of the base
  `list[str]` field fails mypy (list is invariant); the constrained `str` keeps the base type.
- **Renderer:** `SkillEditor` became `settings/nodeFileEditor.ts` `NodeFileEditor({ sourceOf })`; skills and
  instructions each hold one (each its own Monaco engine, started on first Edit). `SloInstructionSource.listDirectory`
  lists the existing files at the root only, from `listSloInstructions`. Section name `slo_instructions`, nav label
  "SLO.md", tabs `[role=tab][data-instruction-path]`, modes `[data-instruction-mode]`.
- **Sidebar 40-day window** (`sidebar/sessionRecency.ts`): a root row is shown when `SidebarRoot.latestUpdatedAt` (newest
  `updatedAt` of the root and every descendant) is within 40 days of `SessionSidebarState.nowMs`, when it is selected, or
  when its `availability` is not `stopped`. A `.side-note` per node counts the hidden roots. It is a renderer filter on
  rows only: tabs, spawn chips and the saved selection still see the helper's full list (200 newest). Constant, not a
  setting (the settings catalog is for `SLO_*` process variables).
- **Test trap: time.** `DesktopApp` takes `clock` (default `Date.now`); `mountDesktopApp` fixes it at
  `SCRIPTED_NOW_MS` = 2026-12-04T12:00Z and the sidebar unit tests pass `nowMs`. Fixture sessions are dated late
  November 2026; with a real clock they would vanish from the sidebar after 2027-01-07.
- **Known limits:** a `~/.slo/SLO.md` that is a symlink out of `~/.slo` is refused (`path_outside_worktree`), so a
  dotfiles-managed SLO.md cannot be edited here; running sessions do not reload instructions; the window is not
  configurable; no Electron visual check of the tabs was run (jsdom + CSP smoke only).

## TUI test waits on the loaded CI runner (114.c)

The CI runner VM has 6 vCPUs and takes two jobs at once (only one of them pytest, since 114.e), so Pilot tests
render and run background turns much more slowly there than locally. Timing flakes never reproduce on a laptop, even in Docker under `-n 6` load.

- **Wait on the condition, never a pause count.** Use `wait_for_condition` (`slo/tests/tui/authentication/_painted_output.py`).
  It polls until the predicate holds and fails after `TUI_CONDITION_TIMEOUT_SECONDS` = 12.0 s of wall-clock time (the
  user's ceiling for TUI waits). Pass `read_last_value` so a CI failure shows what the screen held.
  `pump_until` (`_scroll_settle.py`) gives up silently after about 40 cycles; do not use it for a precondition.
- **`SloTUI._in_flight_task` is always `None` for a prompt.** Since 108.1 the channel poller runs every prompt through
  `TuiTurnRunner`. A test that loops `while app._in_flight_task is not None` waits for nothing. Wait for the visible
  result (the mounted answer, the usage bar) or for `poller.busy is False`.
- **The echo of a channel prompt appears when its run starts, not when the model is called.** `invoke` applies
  forced rows at the iteration-0 boundary before the first provider call. A test that forces a row "mid-run" must first
  wait until the gated model has entered its call (`len(model.provider_calls) == 1`), or the forced row joins the first
  call instead of reviving the run.
- **An abort races the provider call it is meant to stop.** Ctrl+C sets the cooperative abort, and after
  `_ABORT_HARD_CANCEL_GRACE_SECONDS` (2.0 s) the poller hard-cancels the run (`ChannelPoller.cancel_current_after`).
  An abort before the first provider call ends the run with no call; a hard cancel inside a gated call ends it before
  the faux model pops its answer. Either way the aborted run consumes no scripted answer, and the next row gets it.
  A test must abort only after the gated call is entered, and must not release the gate before the aborted run ended,
  unless its script expects both endings.
- **`SessionProgressScreen` is pushed before its task text arrives.** `#task-description` is filled by the first
  `apply_snapshot`; wait for the text, not only for the screen.
- **An idle session is not a finished run (114.h).** `_submit_or_queue_prompt` hands the prompt to the channel
  poller, which starts the run later. A loop that stops as soon as `session.is_running` is False can stop before the
  run began (`test_mounted_openrouter_auth_picker_router_session_and_resume_flow` failed so in CI). Wait for the
  answer in the transcript *and* `is_running is False`, with `wait_for_condition`.
- **Scroll a transcript in tests with user actions, not `scroll_to`.** `scroll_to(y=0)` is not user input: it
  neither enters reading mode nor cancels a pending move to the bottom, so on a slow runner the viewport is still
  following and new content correctly pulls it down (`37.0 == 36.0` in CI). First wait
  until `max_scroll_y > 0` and `_active_pin is None` (Home raises `SkipAction` before layout). Then use
  `action_scroll_home()` and wait until `scroll_y == 0` and `_native_navigation is None`
  (`test_pane_scroll_follow.py`).
- **Start a test's clock after one-time set-up.** A timed block must not cover the first registry open and
  migration; on a slow disk that alone used up the 1 s guard. Call `get_folder` first, then time only the behaviour
  under test (`test_slow_project_home_check_is_bounded_by_the_reserve_budget`).

## Connector session lease: start-up budget vs contention window (114.c)

A cold session lease (`ConnectorLockManager.session_lease`, `slo/src/connectors/locks.py`) used to fail with
`session_lease_busy` after a flat 0.1 s. That 0.1 s also covered its own start-up (in-process gate, lock file,
`connector-flock` worker thread, first `flock`), so on the loaded CI runner a free lease was reported busy and
connect promotion never wrote its journal.

- **Two limits, one owner.** `LockWaitLimitsDAO` carries `_SESSION_LEASE_STARTUP_BUDGET_SECONDS` = 10.0 (whole
  acquisition) and `_SESSION_LEASE_CONTENTION_WINDOW_SECONDS` = 0.1. The window starts only when a `flock` attempt
  finds the lock held (or the in-process gate is held by another task). Slow start-up is never busy; a real
  holder is reported busy in about 0.1 s.
- **Why not a flat 10 s.** Every caller waits for the lease while holding the connection's lifecycle lock
  (exclusive, cross-process). A 10 s contended wait stalls tool-call admission in the process that owns a warm
  session, and breaks `test_competing_service_disconnect_fails_fast_while_telegram_session_is_warm`.
- **Callers do not add their own timeouts.** `ConnectorService` calls `session_lease` directly, and Telegram's
  `_HeldSessionLease` propagates the lease's own error instead of a separate 0.1 s wait.
- **Testing slow start-up honestly.** Block the event loop for 0.5 s just after the session lock file appears
  (`test_session_journal_reconciliation_acquires_uncontended_lease_when_startup_is_slow`). The worker takes the free
  lock meanwhile; a flat timeout fires first and reports busy. A lock held for 0.5 s is contention, not start-up.

## Test hang ceiling and one pytest suite per runner (114.e)

MR !192 failed CI four times on timing flakes. Two causes: concurrent suites on one runner, and no per-test ceiling.

- **Per-test ceiling: 120 s, `thread` method.** `slo/pyproject.toml` sets `timeout = 120` and
  `timeout_method = "thread"` (`pytest-timeout` 2.4.0; 2.5.0 is yanked). A hang fails in two minutes instead of
  holding the CI job until the job times out (one local hang lasted about 12 minutes).
- **Why not `signal`.** Under SIGALRM, pytest-timeout raises its `Failed` (a `BaseException`) wherever the main thread
  is. If that is inside an asyncio callback, `Handle._run` catches it, logs it, and the test runs on: a probe that
  blocked a loop callback for 130 s *passed* under a 5 s `signal` timeout. `thread` always ends the hang.
- **What a timeout looks like under xdist.** `thread` kills the worker: the report says
  `worker 'gwN' crashed while running '<test>'` and xdist starts a new worker. The stack dump is not forwarded from
  the worker; rerun the named test with `-n 0` to see it. Fixture teardown does not run for that test.
- **Headroom.** Full suite in Docker under `-n 6` (2026-12-05): slowest test 46.5 s
  (`test_herdr_full_flow.py::test_enabled_disabled_outside_exact_ordered_parity[retry]`), then several ~30 s
  (`test_sleep_recovery.py`, `test_workflows_wiring.py`, `test_headless_channel.py` send/close race,
  `test_worker_runtime.py`). No test needs `@pytest.mark.timeout`. A test that does must declare it with the reason.
- **One pytest suite at a time in CI.** The `pytest` job has `resource_group: pytest-runner`, so pytest jobs from all
  pipelines (MR, branch push, tag, `main`) run one at a time. Two concurrent suites (the MR pipeline and its
  branch pipeline, same runner, 2026-12-04) had 6 and 11 failures; runs alone had 3 and 1. The cost is queueing:
  an MR push runs the suite twice in sequence.
- **Why not `workflow:rules` to drop duplicate branch pipelines.** The included `secret_detection` job runs in MR
  pipelines only when `AST_ENABLE_MR_PIPELINES == "true"`, which this project does not set; otherwise it runs only in
  branch pipelines. Suppressing branch pipelines for open MRs would silently stop secret detection on MR branches.
  Set that variable first if duplicate pipelines are ever removed.

## Herdr command deadline: configurable range and the 10 s test deadline (114.e)

Every Herdr CLI command runs under one lock-inclusive deadline, `HerdrReporterConfigDAO.command_timeout_seconds`
(`slo/src/agents/slo_agent/herdr/dao.py`), applied by `asyncio.timeout` in `HerdrCliTransport.invoke`. It was pinned
at exactly 1.0 s. On the loaded CI runner the Python fake Herdr sometimes started more than 1.0 s late, so tests
failed with `herdr_command_unavailable` for reasons unrelated to their subject.

- **Range 1.0–12.0 s, default 1.0 s.** `SLO_HERDR_COMMAND_TIMEOUT_SECONDS` overrides it. `HerdrEnvironmentGate`
  reads it; unset or empty keeps 1.0 s, so users see no change. A value that is not a number from 1.0 to 12.0 is
  `herdr_invalid_configuration` (Herdr reporting becomes unavailable), never a silent default. The 12 s ceiling
  keeps a slow Herdr from holding the shared command lock long enough to stall reporting and viewers.
- **Tests use 10 s.** The `fake_herdr` fixture exports `SLO_HERDR_COMMAND_TIMEOUT_SECONDS=10.0` and exposes it as
  `FakeHerdrFixture.command_timeout_seconds`. Session, TUI, CLI and integration tests get it through the normal
  environment path. Tests that build `HerdrReporterConfigDAO` directly pass it themselves
  (`transport_for`, `test_visualizer_acceptance.py`).
- **Deadline-subject tests keep 1.0 s.** A test that proves a timeout keeps the product default: env-path tests
  `monkeypatch.delenv("SLO_HERDR_COMMAND_TIMEOUT_SECONDS")`; direct tests leave the field unset or pass 1.0.
  Examples: `test_mounted_wire_fault_close_authority[timeout-*]` (a 10 s timeout overruns the fixed 2 s close
  budget), `test_runner_retains_child_and_lease_until_final_drain`, `test_ignores_term_timeout`,
  `test_transport_waiter`, `test_reservation_outlives_viewer_deadline`.
- **Known gap.** Many direct-construction Herdr tests (`reporter(root=...)`, `active_reporter`) still use 1.0 s
  with a real fake. If one flakes with `herdr_command_unavailable`, bind `fake_herdr.command_timeout_seconds`
  unless the deadline is its subject.
- **Reading `capture.jsonl` while a fake runs.** The fake may be mid-write. Parse only newline-terminated records
  (`text.split("\n")[:-1]`), as `commands()` in `tests/tui/test_herdr_activation_composed.py` does.
- **Direct-construction tests bind it through the helper (114.h).** `reporter(root=..., command_timeout_seconds=...)`
  (`tests/agents/slo_agent/herdr/test_reporter.py`) and `active_reporter` take the deadline; the
  `owner._config.model_copy(update={"binary_path": ...})` rebinding keeps it. Every Herdr test that runs the fake
  passes `fake_herdr.command_timeout_seconds`, except the deadline subjects: `test_public_timeout_retains_effect`,
  `test_reporter_timeout_does_not_drain_independent_viewer`, and the cases `test_activation_lifetime[timeout|cancel]`
  (the hung fake ends only at the deadline), `test_viewer_lock_waiter_superseded_report_never_spawns[timeout-*]`,
  `test_shutdown_and_patch_cutoffs[release_timeout]`, `test_restore_uncertainty_batch[timeout|stale_timeout]`.
  These are the only Herdr tests that take about 1 s; a newly bound test that suddenly takes about 10 s had the
  deadline as its subject.
- **Fair harness waits in Herdr tests (114.h).** Waits for the fake's capture, a barrier or a drain use a per-file
  `_FAIR_WAIT_SECONDS` = 10.0 (was 0.5–5 s). `test_admitted_effect_survives_but_new_request_is_refused` and
  `test_shutdown_and_patch_cutoffs[stale_between_patches]` failed in CI on 0.5 s and 0.8 s capture waits.
- **Product close budget is fixed at 2.0 s.** `HerdrReporter.close` (`reporter.py`, `_close_deadline = now + 2.0`;
  `HerdrReporterConfigDAO.close_timeout_seconds` is pinned 2.0) bounds every shutdown command. Tests that run
  `close()` with real fake commands (`test_shutdown_and_patch_cutoffs[first_clear_failure]`, `test_shutdown_release`
  sets the same 2 s by hand) can still miss it on a very slow runner. That is a product deadline; tests do not stretch it.


## Settings navigation: the sidebar keeps Settings as its only navigation (114.b.S follow-up)

The user asked for "Settings as the sidebar's only navigation button" and a copyable worktree path. A Slo session
started it (branch `114h-settings-navigation`); the review fixed ownership and finished it.

- **Where each control lives.**

  | Control | Place |
  |---|---|
  | New session (Starting… while the folder picker is open) | Sidebar top, right of the Slo mark. It is an action, not navigation. |
  | Hide | Sidebar row, local stopped sessions only (unchanged). |
  | Settings | Sidebar footer, beside the "Slo" wordmark: the footer's only button. |
  | Providers | Settings › Providers › Manage providers (opens the one provider dialog; `/auth` opens the same one). |
  | Remote nodes: add, connect/retry, disconnect, remove | Settings › Remote nodes. Sidebar node headers show state and failure only (`showsRemoteActions: false`). |
  | Hidden sessions and Restore | Settings › Sessions (local node only). Replaces the sidebar's Show hidden toggle and list. |
  | Environment, SLO.md, User skills | Settings, node-scoped. The node picker hides for Providers, Remote nodes and Sessions. |
  | Copy path | Chat header (beside the path) and editor header (beside "path · branch"). |

- **One owner per behaviour.** `DesktopApp` owns the provider flow and dialog, the node roster, the node actions
  (roster update, follow release, clearing a selection on a removed node) and hide/restore. `SettingsView` reports
  choices through `SettingsActions`; it never calls those bridge methods itself. `RemoteSection` draws the roster
  `DesktopApp` pushes (`showRemoteNodes` from `renderSidebar`) and dispatches through
  `Record<NodeActionControl, …>`; `NodeActionControl` / `isNodeActionControl` live in `sidebar/nodeSection.ts`.
  `SessionsSection` reads `listHiddenSessions` itself and tells the owner to restore.
- **One copy helper.** `TimedCopyFeedback` (`chat/actions/cardCopy.ts`) copies through `copyText` and shows
  Copied / Copy failed for `COPY_FEEDBACK_MS` (1.5 s). The chat's session-id and path buttons and the editor's
  Copy path button use it. `EditorPanel` leaves the button out without `copyText` (the Settings file editors).
- **Trap: opening Settings, then clicking the nav at once.** `SettingsView.open` awaits the node list before it shows
  its default section. It used to show that default over a section the user picked meanwhile; it now skips its
  default when `showSection` ran during the read (`sectionShowCount`). Journey tests click the nav right after the
  page shows, so they catch a regression.
- **Tests.** Journeys with the scripted bridge: `desktopApp.hosting.test.ts` (Hide → Settings › Sessions → Restore,
  refusal toast, unreadable list, New session Starting…), `desktopApp.nodes.test.ts` (Remote nodes: add, refusal,
  actions per state, connect/retry/disconnect, refused connect, remove), `desktopApp.auth.test.ts` (Settings ›
  Providers), `desktopApp.progress.test.ts` / `desktopApp.editor.test.ts` (copy path). The fixture's
  `script.unhideSession` moves a session out of `hiddenSessions`, as the catalog does.

## Packaging Slo Desktop as a macOS DMG

- Moved with the app: see RESEARCH.md in https://gitlab.com/slostack/slo-desktop. The DMGs are published to
  that project's releases, at `https://gitlab.com/slostack/slo-desktop/-/releases/permalink/latest/downloads/slo-desktop-macos-<arch>.dmg`,
  not to Slo's.

## Desktop helper entry operations (07.a.1)

- **Confine the entry, not its target.** `WorktreeConfinement.resolve_entry_inside` follows links in the parent only; the last name is never resolved, so deleting `link -> src` touches only the link. Written `..` is refused even in absolute paths (`_written_path` is not reused); `.git` in any case and `.slo-delete-*` components are `path_invalid`. `resolve_inside` (reads) is unchanged.
- **fd-anchored changes.** `bind_entry` walks root → parent with `O_DIRECTORY|O_NOFOLLOW` (`DirectoryHandle`, `src/utils/directory_handle.py`, the only fd-walker) and every change is an `*at()` call on the held parent, so a folder swapped for a link mid-request redirects nothing; a later bind answers `file_not_found`.
- **No-replace rename, fail closed.** `NoReplaceRenamer` calls `renameatx_np(RENAME_EXCL)` (macOS) or `renameat2(RENAME_NOREPLACE)` (Linux) via ctypes. Missing symbol, other platforms, or `EINVAL/ENOSYS/ENOTSUP/EOPNOTSUPP` → `NoReplaceRenameUnsupportedError` → `rename_unsupported`. Never `os.rename`. `EINVAL` also covers "folder into its own subtree"; the service pre-checks that as `path_invalid`.
- **Create-only commit.** `workspace_create_file` = `write_text_atomically(commit="create_only")`: exclusive temp in the held parent, then no-replace rename (fallback: `os.link`, which also never replaces). `commit="replace"` (saves) is byte-for-byte unchanged.
- **Commit points and the restore rule.** After a commit point (the rename) nothing raises: temp cleanup, `fsync(dir)` and a failed tombstone-sweep start are logged, the answer is still done. Where an undo follows a failed step, only that undo is inside the handler: a successful restore re-raises the original error; a failed case-only restore returns `stopped_halfway` with the visible `.slo-rename-<hex>` as `recovery_path` (a result, because errors never carry paths).
- **Permanent folder delete** renames to hidden `.slo-delete-<hex>` (commit point), answers at once, and a daemon thread runs `shutil.rmtree(name, dir_fd=dup(parent))`. Listings and the file index hide `.slo-delete-*`. No start-up sweep yet: a helper exit mid-sweep leaves the tombstone.
- **Same-device Trash.** `NodeTrash.take` is one no-replace rename into `~/.Trash` (macOS, opened with search access because TCC refuses `O_RDONLY`) or `$XDG_DATA_HOME/Trash/files` (Linux, `.trashinfo` written `O_EXCL` first and removed only if this attempt made it). Device mismatch, links, missing Trash root → `trash_unavailable` with a path-free reason; the desktop then asks separately for a permanent delete. Never creates the Trash root.
- Tests must set `HOME` and `XDG_DATA_HOME` per test (and in the helper's env before start) so they never touch the user's Trash.
- **Stop forwarder root.** `SessionStopForwarder` scans `$HOME/.slo/session-hosts` (`Path.home()`, wired in `helper.py`), not `SLO_HOME`; tests that start detached hosts must set `HOME`.
- **Folder delete safety rule.** `ProjectFolderService._ensure_safe_folder_path` deletes a folder only when the recorded path equals its `realpath` (no symlink in it or its parents) and is a direct child of `<desktop home>/{workspaces|worktrees}/<project>`; otherwise `project_folder_unavailable` and nothing is removed. A path lexically equal but reaching outside through a link is refused.
- **Folder sessions are deleted after the folder.** The folder's sessions (matched by resolved workdir; an unresolvable or empty workdir, e.g. a symlink loop, is "not in the folder") are refused while any is live/headless; after the folder and registry row are gone, liveness is re-read and each session is deleted with its descendants, skipping (logged) any that started meanwhile.

## Desktop language-server process cleanup (07.a.3)

- **Owned process group.** Each server or install step starts as a new group leader (`start_new_session=True`). Idempotent `terminate()` sends `SIGTERM` to the group, waits for the leader up to `OWNED_GROUP_TERM_GRACE_SECONDS` (2.0 s), then sends `SIGKILL` to the group even if the leader already exited and awaits the leader.
- **Linux parent death.** The `python -I -m src.desktop.language_servers.parent_death_exec` shim runs under `sys.executable`, arms `PR_SET_PDEATHSIG` with `SIGKILL`, checks the expected parent PID after `prctl`, and calls `execv` in place if it matches. The signal covers only the leader, not its descendants.
- **Silence watchdog.** Proxy ping/LSP frames or installer input lines reset the daemon thread’s deadline (`NODE_WATCHDOG_SILENCE_SECONDS`, 45 s by default). On silence it sends `SIGKILL` to the active group, if any, without waiting for the event loop, then calls `os._exit(0)` for the proxy or `os._exit(1)` for the installer.
- **One owner per key.** `DesktopHelperInstanceLock` takes a nonblocking exclusive `flock` per worktree/language for the proxy or per server ID for the installer; a twin exits 75 before spawning (73 if the lock is unavailable for another reason). The descriptor is not inherited, so owner death frees the lock even if group members survive; a survivor can briefly overlap the next owner of that key.
- **Cleanup limits.** macOS has no parent-death signal: after abrupt owner death, a server must act on stdin EOF or notice that the proxy PID from `initialize.processId` is gone, and an install step may exit on its next write to the closed output pipe (a quiet step can run to completion into a folder without a manifest, which the next install recreates). `killpg` misses descendants that leave the group (for example, via `setsid` when double-forking), which Slo does not reap; PID reuse can also make the final `SIGKILL` reach a different group.
- **Linux install and verification.** The `-I -m` shim needs Slo installed in the spawning interpreter (`poetry install`, not `--no-root`); source-only imports via cwd or `PYTHONPATH` do not work. Verification of the Linux-only parts of A28/A29 is reserved for task G.3.

## Desktop language-server library reads (07.a.4)

- After the session/language lock, `ExternalSourceRoots` derives Python/Go roots, authorizes them, and hands open `DirectoryHandle`s to `ExternalSourceConfinement`. Python is never run for discovery. The shaped `go env` probe uses a neutral cwd and filtered PATH; failure leaves Go roots empty. Debian `dist-packages`, Python user site-packages, Go shims and typeshed from a PATH-installed server are not discovered.
- `slo/readExternalFile` is proxy-local and returns the same positional chunk/version shape as `workspace_read`. Only the catalog suffixes (`.py`, `.pyi`, `.go`) are readable; worktree confinement is unchanged. A renamed root stays pinned to its original handle; it must not use a replacement path's links to choose a file.

## The sidebar is a full session (120.a.3)

- A sidebar is built through the same steps as the main session: config, `OrchestratorSessionBootstrap.attach`, `prepare_startup`, `start_channel_delivery`. Its tools and prompt equal the parent's by construction.
- Its history starts with one `sidebar_opening` event (no `turn_id`): the instructions, subject, excerpt and a copy of recent parent exchanges, at most 24,576 UTF-8 bytes. Normal replay and compaction carry it; there is no per-question envelope any more.
- The sidebar has its own queue rows on the app's TUI channel, from an `operator:<sidebar id>` participant. Its poller runs with `reply_to_operator=False`; replies to other senders are still written. `send_message(to="parent")` is `not_allowed` (no parent id is bound), so "Send to parent" stays the only route.
- Plugins are shared, never reloaded: `SloAgentSession(plugin_source=parent)` adopts the parent's registry, dispatcher and trust store; `reload_plugins` on it is a no-op.
- `_ensure_agent_ready` builds the agent on a worker thread as one shared build. A cancelled caller does not start a second build; a finished orphan is closed by `close_agent_resources`.
- Because the sidebar now recovers like any session, a model failure mid-turn is retried by the session's own recovery before the reason is shown. Test doubles that fail must fail on every retry, and tool-bound `GatedFauxChatModel` clones must share `provider_calls` explicitly (pydantic copies lists).
- The agent is built on a worker thread while the loop keeps running. It is adopted only if model, reasoning, snapshot, credential and bridge adapter still equal the values it was built from, and never after the session's resources closed.
- Ending a sidebar pauses its poller before aborting, then aborts again just before stopping delivery: `stop` waits for the running turn, so a turn started in between would otherwise have no hard cancel.
- Opening the sidebar's queue never starts the main session's `TuiChannelAdapter`. Without its own poller the main session would accept prompts that nothing runs.

## Steering and stopping a sidebar turn (120.a.4)

- Sidebar prompts are queue rows with `force=True`: they join the running turn at the next boundary, or start a turn when idle.
- An app-level priority binding wins over a modal's own, so `SloTUI.action_interrupt` must route Ctrl+C to a live sidebar first. Otherwise it aborts the parent's turn, or quits Slo.
- Stopping one turn pauses the poller (`aborted`) and must resume it. `_abort_run` pauses with `sidebar_closed` and is only for ending.
- `ChannelPoller` treats a row its boundary inbox has taken as no longer queued, so it can be neither cancelled nor returned to the editor. If the run dies before confirming it, the row is accepted when history has it and requeued otherwise.
