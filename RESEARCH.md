# RESEARCH.md — slo-harness

Distilled, durable project knowledge. Not an activity log.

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
  4096 UTF-8 bytes, then `clipboard.writeText`. The renderer never gets clipboard permission.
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
