---
name: self-awareness
description: Talk to other Slo agents safely, listen for their answers, and combine schedules with channels to get notified, run monitors and track long-running scripts.
when_to_use: When you need another Slo session's help or progress, want to wake yourself later, watch a schedule's outcomes, or track a long-running command.
group: cli
kind: skill
---

# Self-awareness

Talk to other sessions without impersonating the operator. Use the agent messaging tool for collaboration, and combine read-only channel and schedule observations with explicit approval before taking actions. A queued prompt or healthy worker is not a finished task.

## Skill summary

- **Name:** `self-awareness`
- **Description:** Talk to other Slo agents safely, listen for their answers, and combine schedules with channels to get notified, run monitors and track long-running scripts.
- **When to use:** Another session's help or progress, a later wake-up, schedule outcomes, or a long-running command.
- **Group:** `cli`
- **Kind:** `skill`

## Examples

- "Ask the reviewer child what it found."
- "Tell me when the nightly build finishes."
- "Watch the build schedule and report each new result."
- "Show progress from a named session while I wait."
- "Track this long-running shell job and remind me to check it."

## Who you are on a channel

| Sender | Seen by recipient | Policy | Use |
|---|---|---|---|
| `send_message` | sending agent | `MessagingPolicy`: parent, children, launched workflows; note rate limit | any agent on permitted edges |
| `slo channel send` | `$USER (cli)`, the person | no agent messaging policy | person; an agent only with explicit operator approval naming a target |
| schedule firing | `scheduler <name>` | schedule approval | approved schedule, normally your own session |

Use `send_message` to talk to other agents. `slo channel send` sends as the person, not as you. Never run `slo channel send` or `slo channel follow` yourself unless the operator explicitly approved it in this conversation and named the target session. Never create a schedule that targets another session unless the operator named that session.

## Talk to another agent with send_message

A child sends unprompted progress to its parent as a note by default:

<!-- tool-example: send-message -->
```text
send_message(to="parent", text="Step 2 done: 14 files changed, focused tests green.")
```

An orchestrator requests work from a child by task id. This returns `sent` only, not the child's result:

<!-- tool-example: send-message -->
```text
send_message(to="lint-fixer", kind="prompt", text="Also fix ruff E501 in src/cli/channel_wire.py. When done, tell me with send_message(to='parent', kind='note').")
```

The child's own note reaches the parent's context at its next boundary, or the next idle tick:

<!-- tool-example: send-message -->
```text
send_message(to="parent", kind="note", text="E501 fixed in src/cli/channel_wire.py; ruff clean.")
```

When the child knows the parent's message ID, it can correlate its note (the UUID is runtime data):

<!-- tool-example: send-message -->
```text
send_message(to="parent", kind="note", text="Blocked: need the operator to approve the schema change.", in_reply_to_id="<the id of the parent's message>")
```

The automatic reply stored when the child's run finishes does not arrive in the parent's context. The tool can return `sent`, `recipient_closed`, `not_allowed`, or `unknown_recipient`. `sent` means queued, not done. For `recipient_closed`, read the child's result; do not resend. For `not_allowed` with `rate_limited`, wait rather than looping. An unknown recipient or prohibited edge needs a corrected target or operator help, not a CLI bypass.

## Listen for answers

| Answer path | How it reaches you |
|---|---|
| Peer's own `send_message` | A `note` (default child-to-parent) joins your context at your next boundary while running, or at the next idle tick without starting a run. A `prompt` starts a turn or, when forced, joins a running turn if you need to act. |
| `WorkflowNotifier` | Workflow start and phase updates are notes; completed, failed, aborted are terminal prompts. |
| `spawn_sub_agents` | The spawned child's result returns directly to the orchestrator. |

Ask the peer to answer with `send_message` in your request text. Correlate by `in_reply_to_id` when it is set, otherwise by sender. A `reply` row addressed to you never reaches your context: the row is stored but no agent-side reader takes it. A forced prompt that joins a running turn gets no reply row. Never poll a CLI to receive your answer, and never follow your own conversation unless the operator explicitly approved that named session.

## Operator-approved CLI scripts

A person can run these scripts to address a named agent. An agent may do so only after the operator explicitly approved the named target session in this conversation. Start the text with `[from agent <your session name>, approved by the operator]` when the approved agent uses the CLI, because the CLI sends as the person. The CLI sends as the person, so the target's reply is addressed to the person and `send --wait` or `follow` reads it — this is not how agents hear back from each other.

The `message.intermediate` field is a snapshot taken after the turn ends. It lists tool names and IDs only when `availability` is `available`; `unavailable` means unknown, not no tools. Its `reason` explains why attribution could not be established. Tool inputs and outputs are never shown.

Save this E1 script as `channel-send-and-wait.py`. It sends one operator prompt; its CLI return code is preserved.

<!-- runnable-example: channel-send-and-wait -->
```python
"""Send one prompt as the person and wait for the reply addressed to the person."""
import argparse
import json
import subprocess
import sys
import uuid


def main(argv: list[str]) -> int:
    """Report the CLI's correlated outcome without retrying a stored prompt."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session-id", required=True, type=uuid.UUID)
    parser.add_argument("--prompt", required=True)
    parser.add_argument("--timeout-seconds", type=float, default=120.0)
    options = parser.parse_args(argv)
    command = ["slo", "channel", "send", "--json", "--wait", "--timeout", str(options.timeout_seconds),
               "--to", str(options.session_id), "--", options.prompt]
    try:
        completed = subprocess.run(command, capture_output=True, text=True, check=False,
                                   timeout=options.timeout_seconds + 30)
    except subprocess.TimeoutExpired:
        print("unknown: the CLI did not finish; read the conversation before sending again")
        return 1
    if not completed.stdout.strip():
        print(f"no JSON result (exit {completed.returncode}): usage error or interrupted")
        return completed.returncode or 1
    outcome = json.loads(completed.stdout)
    message = outcome["message"]
    if outcome["status"] == "replied":
        print(outcome["reply"]["message_contents"])
    elif outcome["status"] == "accepted":
        print(f"accepted: the agent took message {message['message_id']}; "
              "any reply row is visible with `slo channel follow` — do not resend")
    elif message is not None:
        print(f"{outcome['status']}: message {message['message_id']} is stored; do not resend")
    else:
        print(f"{outcome['status']}: {outcome['error']['code']}; nothing was sent")
    return completed.returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
```

E2 `channel-collaborate.py` can send one operator prompt and follow progress, or listen only with no prompt. It shows every row (including unrelated replies) as progress. Send mode ends successfully only on a reply to its own message. Listen-only watches the named conversation, including child notes to its orchestrator; it never treats an observed reply as an answer. The follower starts after send, so send mode requests history 200 and rejects an initial gap. The deadline starts only when follow starts.

<!-- runnable-example: channel-collaborate -->
```python
"""Follow one approved conversation with a bounded deadline and no resend."""
import argparse
import json
import os
import selectors
import subprocess
import sys
import time
import uuid


def main(argv: list[str]) -> int:
    """Send optionally, follow bounded JSON lines, and always reap the follower."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session-id", required=True, type=uuid.UUID)
    parser.add_argument("--prompt")
    parser.add_argument("--history", type=int, default=0)
    parser.add_argument("--deadline-seconds", type=float, default=600.0)
    options = parser.parse_args(argv)
    message_id = None
    after_index = None
    history = options.history
    if options.prompt is not None:
        try:
            sent = subprocess.run(["slo", "channel", "send", "--json", "--to", str(options.session_id),
                                   "--", options.prompt], capture_output=True, text=True, check=False, timeout=30)
        except subprocess.TimeoutExpired:
            print("send uncertain; read the conversation before sending again")
            return 1
        if not sent.stdout.strip():
            print(f"send unavailable (exit {sent.returncode}); do not resend blindly")
            return sent.returncode or 1
        outcome = json.loads(sent.stdout)
        if outcome["status"] != "queued":
            print(f"{outcome['status']}: {outcome['error']['code'] if outcome['error'] else 'not queued'}")
            return sent.returncode or 1
        message_id = outcome["message"]["message_id"]
        after_index = outcome["message"]["message_index"]
        history = 200
    follower = subprocess.Popen(["slo", "channel", "follow", "--json", "--to", str(options.session_id),
                                 "--history", str(history)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + options.deadline_seconds
    selector = selectors.DefaultSelector()
    try:
        assert follower.stdout is not None
        selector.register(follower.stdout, selectors.EVENT_READ)
        buffer = b""
        first_message = True
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                print("deadline reached; the peer may still answer — do not resend")
                return 124
            if not selector.select(timeout=remaining):
                continue
            chunk = os.read(follower.stdout.fileno(), 65536)
            if not chunk:
                follower.wait(timeout=5)
                return follower.returncode or 1
            buffer += chunk
            while b"\n" in buffer:
                raw, buffer = buffer.split(b"\n", 1)
                line = json.loads(raw)
                if line["kind"] == "error":
                    print("follow error")
                    return 5 if line["error"]["code"] == "unknown_agent" else 1
                if line["kind"] == "agent_closed":
                    print("closed")
                    return 3 if message_id is not None else 0
                row = line["message"]
                index = row["message_index"]
                if first_message and after_index is not None and index > after_index + 1:
                    print("gap: more than 200 rows arrived; use E1 instead")
                    return 1
                first_message = False
                if after_index is not None and index <= after_index:
                    continue
                text = row["message_contents"][:200]
                print(f"#{index} {row['message_type']} {row['sender_name']}: {text}", flush=True)
                if message_id is not None and row["message_type"] == "reply" and row["in_reply_to_id"] == message_id:
                    print(f"reply to {message_id}: {text}", flush=True)
                    return 0
    finally:
        selector.close()
        if follower.stdout is not None:
            follower.stdout.close()
        if follower.poll() is None:
            follower.terminate()
            try:
                follower.wait(timeout=5)
            except subprocess.TimeoutExpired:
                follower.kill()
                follower.wait(timeout=5)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
```

The channel status is not a completion guarantee: `queued` is stored; `accepted` (only `--force --wait`) means the agent took the message and the CLI stops with `reply: null`, though a run-starting prompt may later produce a reply; `replied` has a correlated reply; `timeout` is still stored and **Never resend after `timeout`**; `cancelled` is terminal; `error` did not establish a reply. The operator resolves uncertainty before taking any other action.

## Combine schedules with channels

A schedule wakes your own session. Ask for the approved name, interval, prompt and target first; follow [schedule-operations](../schedule-operations/SKILL.md) for approval, worker health, saved-but-not-operational recovery and deletion. E5 below reports outcomes; a healthy worker is not proof of completion.

```sh
slo schedule report --schedule "long-job monitor" --days 1 --json
slo schedule status --schedule "long-job monitor" --json
```

An invocation with `completed`, `run_failed`, `failed` or `skipped` is terminal. A `delivered` row with `reply_message_id` is replied; otherwise `cancelled_at` means cancelled; otherwise `channel_row_gone_at` means outcome unknown; otherwise it is unfinished. `pending` and `running` are unfinished. An outcome you cannot see is unknown, not failed.

`trigger --json` returns an invocation `id` with status `pending`: queued, not run. For a continuous schedule whose session reference resolves to an agent, the channel row's `message_id` equals that invocation `id`.

```sh
slo schedule trigger --schedule "long-job monitor" --json
```

## Track a long-running OS script

Save E3 as `os-job-launch.sh`. Set `TMPDIR` to a private writable directory if needed. The job writes its status atomically in a new directory outside the Slo home. A missing `status.json` means not finished, never failed.

<!-- runnable-example: os-job-launch -->
```sh
: "${JOB_COMMAND:?set JOB_COMMAND to the command to run}"
STATE_DIR="$(mktemp -d)"
nohup sh -c '
  echo "$$" >"$0/pid"
  sh -c "$1" >"$0/log" 2>&1
  printf "{\"exit_code\": %d}\n" "$?" >"$0/status.tmp" && mv "$0/status.tmp" "$0/status.json"
' "$STATE_DIR" "$JOB_COMMAND" >/dev/null 2>&1 &
echo "$STATE_DIR"
```

Save E4 as `os-job-status.py`. It reads only the job's state. `unknown` means the job stopped without writing its status; do not call that failure or restart it. A PID can be reused, so describe `running` as "still running as far as its PID shows" and let the operator decide when to stop waiting.

<!-- runnable-example: os-job-status -->
```python
"""Read one launched job's status without changing it."""
import argparse
import json
import os
from pathlib import Path
import sys


def main(argv: list[str]) -> int:
    """Classify the atomic status, live PID or missing job evidence."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    options = parser.parse_args(argv)
    directory = options.state_dir
    log = directory / "log"
    try:
        tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-5:]
    except OSError:
        tail = []
    try:
        status = json.loads((directory / "status.json").read_text(encoding="utf-8"))
        if type(status["exit_code"]) is int:
            print(json.dumps({"state": "finished", "exit_code": status["exit_code"], "log_tail": tail}))
            return 0
    except (OSError, ValueError, KeyError, TypeError):
        pass
    state = "unknown"
    try:
        pid = int((directory / "pid").read_text(encoding="utf-8"))
        os.kill(pid, 0)
        state = "running"
    except PermissionError:
        state = "running"
    except (OSError, ValueError):
        pass
    print(json.dumps({"state": state, "exit_code": None, "log_tail": tail}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
```

After user approval, E6 `os-job-monitor.sh` schedules a wake-up to this agent's own session. `OWN_SESSION` is your own ID or unique name as explicitly provided or unambiguously shown by agent discovery; do not guess. If `add` saved the schedule but returned `operational: false`, start the same ID using schedule-operations; do not add a duplicate.

<!-- runnable-example: os-job-monitor -->
```sh
: "${OWN_SESSION:?set OWN_SESSION to this session's id or unique name}"
: "${STATE_DIR:?set STATE_DIR to the directory printed by the launcher}"
: "${STATUS_SCRIPT:?set STATUS_SCRIPT to the saved os-job-status script}"
slo schedule add --name "long-job monitor" --interval-seconds 120 \
  --session-mode continuous --session-reference "$OWN_SESSION" \
  --coalescing-mode latest_by_key --coalescing-key long-job-monitor --json \
  --prompt "Run: python3 '$STATUS_SCRIPT' --state-dir '$STATE_DIR'. If running, post one short progress line. If finished, report exit_code once and ask me to confirm deleting the schedule 'long-job monitor'. If unknown, say so and do not restart the job."
slo schedule status --schedule "long-job monitor" --json
```

## Notify once on an event

E5 `schedule-outcome-watch.py` makes a read-only pass through the newest 20 invocations, then separately records which outcomes you actually reported. First list new outcomes, report them in your own conversation (or to your parent with `send_message`), then call `--acknowledge` with exactly those IDs. This is at-least-once: after a crash you may report an outcome twice. A missing report row is unknown; the report window does not prove that an absent invocation failed. `cancelled` means the scheduled prompt was cancelled (for example, superseded); nothing ran for it. `outcome_unknown` means the message was pruned before Slo copied its outcome: never claim done or failed.

<!-- runnable-example: schedule-outcome-watch -->
```python
"""List new schedule outcomes or atomically acknowledge already reported IDs."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid


def outcome_of(row: dict) -> str | None:
    """Classify one invocation by the first conclusive outcome field."""
    status = row["status"]
    if status in {"completed", "run_failed", "failed", "skipped"}:
        return status
    if status == "delivered":
        if row["reply_message_id"]:
            return "replied"
        if row["cancelled_at"]:
            return "cancelled"
        if row["channel_row_gone_at"]:
            return "outcome_unknown"
    return None


def main(argv: list[str]) -> int:
    """Read a bounded report, or acknowledge outcomes after reporting them."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", required=True)
    parser.add_argument("--state-file", required=True, type=Path)
    parser.add_argument("--days", type=int, default=1)
    parser.add_argument("--acknowledge", nargs="*", type=uuid.UUID)
    options = parser.parse_args(argv)
    state_file = options.state_file
    try:
        acknowledged = json.loads(state_file.read_text(encoding="utf-8"))["acknowledged"]
    except FileNotFoundError:
        acknowledged = []
    if options.acknowledge is not None:
        added = 0
        for identifier in options.acknowledge:
            value = str(identifier)
            if value not in acknowledged:
                acknowledged.append(value)
                added += 1
        temporary = Path(str(state_file) + ".tmp")
        temporary.write_text(json.dumps({"acknowledged": acknowledged[-500:]}), encoding="utf-8")
        os.replace(temporary, state_file)
        print(added)
        return 0
    try:
        completed = subprocess.run(["slo", "schedule", "report", "--schedule", options.schedule,
                                    "--days", str(options.days), "--json"], capture_output=True,
                                   text=True, check=False, timeout=30)
    except subprocess.TimeoutExpired:
        print("report unavailable (exit 124)")
        return 124
    if completed.returncode != 0:
        print(f"report unavailable (exit {completed.returncode})")
        return completed.returncode
    report = json.loads(completed.stdout)
    new_outcomes = []
    unfinished = []
    for row in report["recent_invocations"]:
        outcome = outcome_of(row)
        if outcome is None:
            unfinished.append(row["id"])
        elif row["id"] not in acknowledged:
            new_outcomes.append({key: row.get(key) for key in
                                 ("id", "status", "due_at", "run_exit_code", "reply_message_id",
                                  "cancel_reason", "failure_reason", "skip_reason")} | {"outcome": outcome})
    print(json.dumps({"new_outcomes": new_outcomes, "unfinished": unfinished,
                      "note": "Only the newest 20 invocations in the window are visible; absence is unknown."}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
```

## Guidance

1. Talk to other agents only with `send_message`. `sent` means queued, not done. Ask the peer to answer with `send_message`; an automatic reply row does not reach your context.
2. Run CLI send/follow only with explicit operator approval naming the target session; prefix approved CLI text with the attribution tag.
3. A schedule you create targets your own session unless the operator named another. Follow schedule-operations for approval, health, recovery and deletion.
4. Healthy does not mean finished. Worker health, `pending` and `delivered` invocations and queued messages are not results.
5. A missing report row is unknown. Never re-trigger or resend because of it.
6. Take at most one recovery action per monitor turn; ask before deleting a schedule.
7. Never read or edit Slo's internal stores or another session's files.
8. Every script you write has a deadline and cleans up its child processes.

## Statuses and exit codes

| Source | Value | Meaning |
|---|---|---|
| channel CLI | 0 | `agents` listed; `send` queued, accepted or replied; `follow` ended on closure or Ctrl+C |
| channel CLI | 1 | queue unavailable, internal error, cancellation for a non-closing reason, or Ctrl+C during `send` |
| channel CLI | 2 | usage error (no JSON) |
| channel CLI | 3 | agent closed, or cancelled because the agent finished |
| channel CLI | 5 | unknown or ambiguous agent |
| channel CLI | 124 | wait timed out; the row stays queued |
| `send_message` | `sent`, `recipient_closed`, `not_allowed`, `unknown_recipient` | sent is queued; `rate_limited` reason under not_allowed means wait |
| schedule invocation | `completed`, `run_failed`, `failed`, `skipped` | terminal stored status |
| schedule invocation | `delivered` + `reply_message_id` | replied |
| schedule invocation | `delivered` + `cancelled_at` | cancelled (terminal) |
| schedule invocation | `delivered` + `channel_row_gone_at` | outcome_unknown (terminal, not success/failure) |
| schedule invocation | `pending`, `running`, or other `delivered` | unfinished |
