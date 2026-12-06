"""Executable contract for the self-awareness skill."""

from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from src.agents.skills.registry import SkillRegistry
from src.agents.slo_agent.skills.service import SkillsLoader
from src.agents.slo_agent.channel_delivery.send_tool import SendMessageSchemaDAO
from tests.agents.skills.skill_examples import (
    assert_registered_command,
    fenced_cli_commands,
    read_argv_log,
    runnable_examples,
    write_cli_wrapper,
)
from tests.schedules.worker_processes import retire_workers_under

SKILLS_DIR = Path(__file__).resolve().parents[3] / "skills"
SKILL_PATH = SKILLS_DIR / "cli" / "self-awareness" / "SKILL.md"
EXAMPLE_NAMES = {
    "channel-send-and-wait",
    "channel-collaborate",
    "os-job-launch",
    "os-job-status",
    "schedule-outcome-watch",
    "os-job-monitor",
}
HEADINGS = [
    "Skill summary",
    "Examples",
    "Who you are on a channel",
    "Talk to another agent with send_message",
    "Listen for answers",
    "Operator-approved CLI scripts",
    "Combine schedules with channels",
    "Track a long-running OS script",
    "Notify once on an event",
    "Guidance",
    "Statuses and exit codes",
]


@pytest.fixture(autouse=True)
def _retire_example_workers(tmp_path: Path, isolated_slo_home: Path) -> Iterator[None]:
    """Retire shared workers started by disposable examples."""
    yield
    retire_workers_under(roots=[tmp_path, isolated_slo_home])


def _text() -> str:
    """Read the authored skill through an absolute checkout path."""
    return SKILL_PATH.read_text(encoding="utf-8")


def _examples(*, tmp_path: Path) -> dict[str, Path]:
    """Extract each example as a runnable file under the test's own directory."""
    examples = runnable_examples(text=_text())
    assert set(examples) == EXAMPLE_NAMES
    directory = tmp_path / "examples"
    directory.mkdir()
    paths: dict[str, Path] = {}
    for slug, example in examples.items():
        suffix = ".py" if example.language == "python" else ".sh"
        path = directory / (slug + suffix)
        path.write_text(example.source + "\n", encoding="utf-8")
        if suffix == ".py":
            compile(example.source, slug, "exec")
            assert "def main(" in example.source and 'if __name__ == "__main__"' in example.source
        else:
            _assert_shell_names_are_bound(slug=slug, source=example.source)
        paths[slug] = path
    return paths


def _assert_shell_names_are_bound(*, slug: str, source: str) -> None:
    """Every named parameter, even in quoted inner scripts, is assigned or validated."""
    used = set(re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", source))
    assigned = set(re.findall(r"(?:^|[\s;])([A-Za-z_][A-Za-z0-9_]*)=", source, flags=re.MULTILINE))
    validated = set(re.findall(r'^: "\$\{([A-Za-z_][A-Za-z0-9_]*):\?', source, flags=re.MULTILINE))
    assert used, slug
    assert used <= assigned | validated, f"{slug}: unbound {sorted(used - assigned - validated)}"


def _sections() -> dict[str, str]:
    """Split the skill into its ``## `` sections, keyed by heading."""
    return dict(re.findall(r"^## ([^\n]+)\n(.*?)(?=^## |\Z)", _text(), flags=re.MULTILINE | re.DOTALL))


SECTION_PHRASES: dict[str, tuple[str, ...]] = {
    "Who you are on a channel": (
        "Use `send_message` to talk to other agents",
        "`slo channel send` sends as the person, not as you",
        "Never run `slo channel send` or `slo channel follow` yourself unless the operator explicitly "
        "approved it in this conversation and named the target session",
        "Never create a schedule that targets another session unless the operator named that session",
    ),
    "Talk to another agent with send_message": ("`sent` means queued, not done",),
    "Listen for answers": (
        "Ask the peer to answer with `send_message`",
        "A `reply` row addressed to you never reaches your context",
        "A forced prompt that joins a running turn gets no reply row",
        "Correlate by `in_reply_to_id` when it is set, otherwise by sender",
    ),
    "Operator-approved CLI scripts": (
        "Start the text with `[from agent <your session name>, approved by the operator]`",
        "The CLI sends as the person, so the target's reply is addressed to the person and "
        "`send --wait` or `follow` reads it — this is not how agents hear back from each other.",
        "the agent took the message",
        "Never resend after `timeout`",
        "`unavailable` means unknown, not no tools",
    ),
    "Combine schedules with channels": (
        "A schedule wakes your own session",
        "../schedule-operations/SKILL.md",
        "An outcome you cannot see is unknown, not failed",
        'slo schedule trigger --schedule "long-job monitor" --json',
        'slo schedule report --schedule "long-job monitor" --days 1 --json',
        'slo schedule status --schedule "long-job monitor" --json',
    ),
    "Track a long-running OS script": (
        "A missing `status.json` means not finished, never failed",
        "`unknown` means the job stopped without writing its status",
    ),
    "Notify once on an event": ("This is at-least-once: after a crash you may report an outcome twice",),
    "Guidance": (
        "`sent` means queued, not done",
        "Healthy does not mean finished",
        "A missing report row is unknown",
    ),
    "Statuses and exit codes": (
        "| channel CLI | 0 | `agents` listed; `send` queued, accepted or replied; "
        "`follow` ended on closure or Ctrl+C |",
        "| channel CLI | 1 | queue unavailable, internal error, cancellation for a non-closing reason, "
        "or Ctrl+C during `send` |",
        "| channel CLI | 2 | usage error (no JSON) |",
        "| channel CLI | 3 | agent closed, or cancelled because the agent finished |",
        "| channel CLI | 5 | unknown or ambiguous agent |",
        "| channel CLI | 124 | wait timed out; the row stays queued |",
    ),
}


def _env(*, tmp_path: Path, isolated_slo_home: Path) -> dict[str, str]:
    """Confine all CLI stores and temporary files to this test."""
    temp = tmp_path / "tmp"
    temp.mkdir(exist_ok=True)
    return {
        **os.environ,
        "SLO_HOME": str(isolated_slo_home),
        "SLO_SCHEDULES_DIR": str(tmp_path / "schedules"),
        "TMPDIR": str(temp),
        "PATH": str(tmp_path / "bin") + os.pathsep + os.environ["PATH"],
        "PYTHONPATH": str(SKILLS_DIR.parent),
    }


def test_self_awareness_is_discoverable_once() -> None:
    """A1: both loaders find exactly one authored CLI skill and its index entry."""
    entries = SkillRegistry.load(skills_dir=SKILLS_DIR)
    found = [entry for entry in entries if entry.name == "self-awareness"]
    assert len(found) == 1
    assert found[0].location == "skills/cli/self-awareness/SKILL.md"
    assert found[0].group == "cli"
    assert {entry.name for entry in SkillsLoader.load(skills_dir=str(SKILLS_DIR))} >= {
        "self-awareness",
        "schedule-operations",
    }
    index = (SKILLS_DIR / "INDEX.md").read_text(encoding="utf-8")
    assert index.count("Path: `skills/cli/self-awareness/SKILL.md`") == 1
    assert f"{len(entries)} skills across 14 groups" in (SKILLS_DIR.parent / "README.md").read_text(
        encoding="utf-8"
    )


def test_skill_sections_and_identity_rules() -> None:
    """A2: identity, observation and unknown outcomes are taught in order."""
    text = _text()
    headings = re.findall(r"^## (.+)$", text, flags=re.MULTILINE)
    assert headings == HEADINGS
    assert text.count("## Guidance") == 1
    sections = _sections()
    for heading, phrases in SECTION_PHRASES.items():
        for phrase in phrases:
            assert phrase in sections[heading], f"{heading!r} lacks {phrase!r}"
    assert len(re.findall(r"^\| channel CLI \|", sections["Statuses and exit codes"], flags=re.MULTILINE)) == 6
    listen = sections["Listen for answers"]
    assert "arrive in your own inbox" not in listen
    assert "gets one `reply` row whose `in_reply_to_id` is your message" not in listen
    for forbidden in ("channels.db", "schedules.db", "events.jsonl", ".schedule-engine", ".schedule-worker"):
        assert forbidden not in text


def test_every_fenced_cli_command_is_registered() -> None:
    """A2: every literal shell command names a registered CLI verb and flags."""
    text = _text()
    commands = [
        *fenced_cli_commands(text=text, command_prefix="slo channel"),
        *fenced_cli_commands(text=text, command_prefix="slo schedule"),
    ]
    assert commands
    for command in commands:
        assert_registered_command(argv=shlex.split(command)[1:])


def test_cli_send_and_follow_examples_only_in_operator_section() -> None:
    """A3: no executable send/follow is taught outside approved scripts."""
    for heading, body in re.findall(r"^## (.+)\n(.*?)(?=^## |\Z)", _text(), flags=re.MULTILINE | re.DOTALL):
        for block in re.findall(r"```[^\n]*\n(.*?)```", body, flags=re.DOTALL):
            if re.search(
                r"slo channel (?:send|follow)|[\"']channel[\"']\s*,\s*[\"'](?:send|follow)[\"']", block
            ):
                assert heading == "Operator-approved CLI scripts"
    operator = _text().split("## Operator-approved CLI scripts", 1)[1].split("## Combine schedules", 1)[0]
    assert (
        "explicitly approved" in operator
        and "[from agent <your session name>, approved by the operator]" in operator
    )


def _tool_arguments() -> list[dict[str, object]]:
    """Parse the four shown tool calls without evaluating arbitrary skill text."""
    blocks = re.findall(r"<!-- tool-example: send-message -->\n```text\n(.*?)\n```", _text(), flags=re.DOTALL)
    calls: list[dict[str, object]] = []
    for block in blocks:
        expression = ast.parse(source=block.strip(), mode="eval").body
        assert isinstance(expression, ast.Call) and isinstance(expression.func, ast.Name)
        assert expression.func.id == "send_message"
        calls.append(
            {keyword.arg: ast.literal_eval(keyword.value) for keyword in expression.keywords if keyword.arg}
        )
    return calls


def test_send_message_examples_match_the_tool_schema() -> None:
    """A4: each tool example is valid and teaches answer correlation."""
    calls = _tool_arguments()
    assert len(calls) == 4
    assert calls[0]["to"] == "parent" and "kind" not in calls[0]
    assert calls[1]["to"] == "lint-fixer" and "send_message" in str(calls[1]["text"])
    for arguments in calls[2:]:
        assert arguments["to"] == "parent" and arguments["kind"] == "note"
    assert ["in_reply_to_id" in arguments for arguments in calls] == [False, False, False, True]
    for arguments in calls:
        if "in_reply_to_id" in arguments:
            arguments["in_reply_to_id"] = str(uuid4())
        SendMessageSchemaDAO.model_validate(arguments)


def test_os_job_examples_report_finished_running_and_unknown(tmp_path: Path, isolated_slo_home: Path) -> None:
    """A7: launcher atomically settles, and status distinguishes live and dead PIDs."""
    scripts = _examples(tmp_path=tmp_path)
    env = _env(tmp_path=tmp_path, isolated_slo_home=isolated_slo_home)
    env["JOB_COMMAND"] = "echo started; exit 3"
    launched = subprocess.run(
        ["sh", "-eu", str(scripts["os-job-launch"])],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert launched.returncode == 0, launched.stderr
    state = Path(launched.stdout.strip())
    assert state.resolve().is_relative_to(tmp_path.resolve())
    for _ in range(100):
        if (state / "status.json").exists():
            break
        time.sleep(0.1)
    assert json.loads((state / "status.json").read_text(encoding="utf-8")) == {"exit_code": 3}

    def status(directory: Path) -> dict[str, object]:
        """Run the actual reader against one state directory."""
        result = subprocess.run(
            [sys.executable, "-I", str(scripts["os-job-status"]), "--state-dir", str(directory)],
            cwd=tmp_path,
            env=env,
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    assert status(state) == {"state": "finished", "exit_code": 3, "log_tail": ["started"]}
    live = tmp_path / "live"
    live.mkdir()
    (live / "pid").write_text(str(os.getpid()), encoding="utf-8")
    assert status(live)["state"] == "running"
    reaped = subprocess.Popen([sys.executable, "-I", "-c", "pass"])
    reaped.wait(timeout=10)
    dead = tmp_path / "dead"
    dead.mkdir()
    (dead / "pid").write_text(str(reaped.pid), encoding="utf-8")
    assert status(dead)["state"] == "unknown"


def _line_indexes(*, lines: list[str], pattern: str) -> list[int]:
    """Positions of stdout lines that match one pattern exactly."""
    return [index for index, line in enumerate(lines) if re.fullmatch(pattern, line)]


async def test_peer_answer_reaches_the_asker_as_a_note_and_its_reply_row_does_not(tmp_path: Path) -> None:
    """A11: a real child note reaches the parent boundary; an automatic reply does not."""
    from src.agents.slo_agent.channel_delivery.boundary_inbox import ChannelBoundaryInbox
    from src.agents.slo_agent.channel_delivery.policy import MessagingPolicy
    from src.agents.slo_agent.channel_delivery.reply_writer import ReplyWriter
    from src.agents.slo_agent.channel_delivery.send_tool import SendMessageResultDAO, SendMessageTool
    from src.agents.slo_agent.channel_delivery.turn_runner import TurnOutcomeDAO
    from src.agents.slo_agent.orchestrator.dao import ChildDirectoryEntryDAO
    from src.channels.gateway import ChannelGateway
    from src.channels.repository import ChannelRepository

    gateway = ChannelGateway(repository=ChannelRepository(db_path=tmp_path / "channels.db"))
    await gateway.open()
    parent, child = uuid4(), uuid4()
    try:
        await gateway.register_agent(session_id=parent, name="orchestrator wf-1")
        await gateway.register_agent(session_id=child, name="lint-fixer (child of wf-1)")
        parent_tool = SendMessageTool.build(
            gateway=gateway,
            policy=MessagingPolicy(
                self_id=parent,
                parent_id=None,
                children=lambda: [
                    ChildDirectoryEntryDAO(task_id="lint-fixer", session_id=child, state="running")
                ],
                launched_workflows=lambda: [],
            ),
            self_id=parent,
        )
        child_tool = SendMessageTool.build(
            gateway=gateway,
            policy=MessagingPolicy(
                self_id=child, parent_id=parent, children=lambda: [], launched_workflows=lambda: []
            ),
            self_id=child,
        )
        calls = _tool_arguments()
        sent = SendMessageResultDAO.model_validate_json(await parent_tool.ainvoke(calls[1]))
        assert sent.status == "sent" and sent.message_id is not None
        prompt = await gateway.find_message(message_id=sent.message_id)
        assert prompt is not None and prompt.message_type == "prompt" and prompt.forced_at is not None
        await gateway.accept(message_id=prompt.id)
        await ReplyWriter(gateway=gateway).write(
            request=prompt, outcome=TurnOutcomeDAO(status="completed", final_text="done")
        )
        answer = {**calls[3], "in_reply_to_id": str(prompt.id)}
        answered = SendMessageResultDAO.model_validate_json(await child_tool.ainvoke(answer))
        assert answered.status == "sent"
        deliveries = await ChannelBoundaryInbox(gateway=gateway, agent_id=parent).take(iteration=1)
        assert len(deliveries) == 1 and deliveries[0].kind == "note"
        assert deliveries[0].text == calls[3]["text"] and deliveries[0].message_id == answered.message_id
        pending = await gateway.list_pending_inbound_messages(recipient_id=parent)
        assert any(
            row.message_type == "reply" and row.in_reply_to_id == prompt.id and row.accepted_at is None
            for row in pending
        )
        assert any(row.id == answered.message_id and row.in_reply_to_id == prompt.id for row in pending)
    finally:
        await gateway.close()


async def test_send_and_wait_example_handles_reply_timeout_and_unknown(
    tmp_path: Path, isolated_slo_home: Path
) -> None:
    """A5: CLI-user reply, timeout without resend and unknown target are distinct."""
    from src.channels.gateway import ChannelGateway
    from tests.channel_responder import AgentResponder

    scripts = _examples(tmp_path=tmp_path)
    argv_log = tmp_path / "argv.jsonl"
    write_cli_wrapper(bin_dir=tmp_path / "bin", argv_log=argv_log)
    env = _env(tmp_path=tmp_path, isolated_slo_home=isolated_slo_home)
    gateway = await ChannelGateway.default()
    target = uuid4()
    try:
        await gateway.register_agent(session_id=target, name="responder")

        def execute(*, session_id: str, timeout: str) -> subprocess.CompletedProcess[str]:
            """Drive the saved example with bounded waits against the real CLI."""
            return subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(scripts["channel-send-and-wait"]),
                    "--session-id",
                    session_id,
                    "--prompt",
                    "hello",
                    "--timeout-seconds",
                    timeout,
                ],
                cwd=tmp_path,
                env=env,
                text=True,
                capture_output=True,
                timeout=35,
                check=False,
            )

        with AgentResponder(agent_id=target, answer="finished"):
            replied = await asyncio.to_thread(execute, session_id=str(target), timeout="5")
        assert replied.returncode == 0 and "finished" in replied.stdout
        timed_out = await asyncio.to_thread(execute, session_id=str(target), timeout="0.5")
        assert timed_out.returncode == 124 and "do not resend" in timed_out.stdout
        pending = await gateway.list_pending_inbound_messages(recipient_id=target)
        assert len(pending) == 1 and str(pending[0].id) in timed_out.stdout
        unknown = await asyncio.to_thread(execute, session_id=str(uuid4()), timeout="0.5")
        assert unknown.returncode == 5 and "nothing was sent" in unknown.stdout
        assert len(await gateway.list_pending_inbound_messages(recipient_id=target)) == 1
        for entry in read_argv_log(argv_log=argv_log):
            assert_registered_command(argv=entry.argv)
    finally:
        await gateway.close()


async def test_monitor_example_creates_an_operational_self_schedule(
    tmp_path: Path, isolated_slo_home: Path
) -> None:
    """A8: the shell example creates an operational own-session monitor."""
    from src.channels.gateway import ChannelGateway
    from tests.schedules.worker_processes import live_worker_pids

    scripts = _examples(tmp_path=tmp_path)
    argv_log = tmp_path / "argv.jsonl"
    write_cli_wrapper(bin_dir=tmp_path / "bin", argv_log=argv_log)
    env = _env(tmp_path=tmp_path, isolated_slo_home=isolated_slo_home)
    gateway = await ChannelGateway.default()
    target = uuid4()
    try:
        await gateway.register_agent(session_id=target, name="monitor target")
        env.update(
            OWN_SESSION=str(target),
            STATE_DIR=str(tmp_path / "job"),
            STATUS_SCRIPT=str(scripts["os-job-status"]),
        )
        result = await asyncio.to_thread(
            subprocess.run,
            ["sh", "-eu", str(scripts["os-job-monitor"])],
            cwd=tmp_path,
            env=env,
            text=True,
            capture_output=True,
            timeout=40,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        lines = [json.loads(line) for line in result.stdout.splitlines()]
        assert lines[0]["operational"] is True
        assert lines[1]["worker"]["state"] == "healthy"
        assert lines[0]["session_reference"] == str(target)
        assert lines[0]["coalescing_mode"] == "latest_by_key"
        assert live_worker_pids(schedules_dir=tmp_path / "schedules")
        for entry in read_argv_log(argv_log=argv_log):
            assert_registered_command(argv=entry.argv)
    finally:
        await gateway.close()


async def test_collaborate_example_correlates_only_its_reply_and_always_reaps_follower(
    tmp_path: Path, isolated_slo_home: Path
) -> None:
    """A6: follow shows peer progress, correlates replies, bounds time and reaps."""
    from datetime import datetime, timezone
    from src.cli.channel_wire import ChannelFollowMessageLineDAO, ChannelMessageViewDAO, ChannelSendResultDAO
    from src.channels.gateway import ChannelGateway
    from src.agents.slo_agent.channel_delivery.policy import MessagingPolicy
    from src.agents.slo_agent.channel_delivery.send_tool import SendMessageTool
    from src.agents.slo_agent.channel_delivery.reply_writer import ReplyWriter
    from src.agents.slo_agent.channel_delivery.turn_runner import TurnOutcomeDAO
    from tests.agents.skills.skill_examples import (
        ScriptedCliRuleDAO,
        ScriptedCliScenarioDAO,
        write_scripted_cli,
    )

    scripts = _examples(tmp_path=tmp_path)
    argv_log = tmp_path / "argv.jsonl"
    write_cli_wrapper(bin_dir=tmp_path / "bin", argv_log=argv_log)
    env = _env(tmp_path=tmp_path, isolated_slo_home=isolated_slo_home)
    gateway = await ChannelGateway.default()
    parent, child = uuid4(), uuid4()
    await gateway.register_agent(session_id=parent, name="orchestrator wf-1")
    await gateway.register_agent(session_id=child, name="lint-fixer (child of wf-1)")
    child_tool = SendMessageTool.build(
        gateway=gateway,
        policy=MessagingPolicy(
            self_id=child, parent_id=parent, children=lambda: [], launched_workflows=lambda: []
        ),
        self_id=child,
    )

    def command(*, prompt: str | None = None, deadline: str = "10", session: UUID | None = None) -> list[str]:
        """Construct a finite collaborator invocation."""
        argv = [
            sys.executable,
            "-I",
            str(scripts["channel-collaborate"]),
            "--session-id",
            str(session or parent),
            "--deadline-seconds",
            deadline,
        ]
        if prompt is not None:
            argv.extend(["--prompt", prompt])
        return argv

    async def follow_started(*, count: int) -> None:
        """Wait for the actual follower CLI start, not a guessed sleep."""
        for _ in range(100):
            if (
                len(
                    [
                        entry
                        for entry in read_argv_log(argv_log=argv_log)
                        if entry.argv[:2] == ["channel", "follow"]
                    ]
                )
                >= count
            ):
                return
            await asyncio.sleep(0.1)
        pytest.fail("follower did not start")

    def assert_reaped(*, count: int) -> None:
        """Prove the last started follower process is gone."""
        follows = [
            entry for entry in read_argv_log(argv_log=argv_log) if entry.argv[:2] == ["channel", "follow"]
        ]
        assert len(follows) == count
        with pytest.raises(ProcessLookupError):
            os.kill(follows[-1].pid, 0)

    try:
        earlier = await asyncio.to_thread(
            subprocess.run,
            [
                str(tmp_path / "bin" / "slo"),
                "channel",
                "send",
                "--json",
                "--to",
                str(parent),
                "--",
                "earlier question",
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert earlier.returncode == 0
        p0 = json.loads(earlier.stdout)["message"]["message_id"]
        process = subprocess.Popen(
            command(prompt="lint status?"),
            cwd=tmp_path,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            await follow_started(count=1)
            pending = await gateway.list_pending_inbound_messages(recipient_id=parent)
            p1 = next(row for row in pending if str(row.id) != p0 and row.message_type == "prompt")
            await child_tool.ainvoke({"to": "parent", "text": "working on it"})
            p0_row = await gateway.find_message(message_id=UUID(p0))
            assert p0_row is not None
            await gateway.accept(message_id=p0_row.id)
            await ReplyWriter(gateway=gateway).write(
                request=p0_row, outcome=TurnOutcomeDAO(status="completed", final_text="earlier answer")
            )
            await gateway.accept(message_id=p1.id)
            await ReplyWriter(gateway=gateway).write(
                request=p1, outcome=TurnOutcomeDAO(status="completed", final_text="lint clean")
            )
            stdout, stderr = await asyncio.to_thread(process.communicate, timeout=15)
            assert process.returncode == 0, stderr
            lines = stdout.splitlines()
            note_at = _line_indexes(lines=lines, pattern=r"#\d+ note lint-fixer \(child of wf-1\): working on it")
            decoy_at = _line_indexes(lines=lines, pattern=r"#\d+ reply orchestrator wf-1: earlier answer")
            answer_at = _line_indexes(lines=lines, pattern=re.escape(f"reply to {p1.id}: lint clean"))
            assert len(note_at) == len(decoy_at) == len(answer_at) == 1, stdout
            assert note_at[0] < decoy_at[0] < answer_at[0]
            assert f"reply to {p0}" not in stdout
            assert any(
                row.in_reply_to_id == p1.id and row.accepted_at is None
                for row in await gateway.list_pending_inbound_messages(recipient_id=p0_row.sender_id)
            )
            assert_reaped(count=1)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
        closing = subprocess.Popen(
            command(prompt="close"),
            cwd=tmp_path,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            await follow_started(count=2)
            await gateway.close_agent(session_id=parent, reason="session_closed")
            closed_stdout, closed_stderr = await asyncio.to_thread(closing.communicate, timeout=15)
            assert closing.returncode == 3 and closed_stdout.strip().endswith("closed"), closed_stderr
            assert_reaped(count=2)
        finally:
            if closing.poll() is None:
                closing.kill()
                closing.wait(timeout=5)
        # (d) listens on a fresh orchestrator so its history holds only this note.
        listener = uuid4()
        await gateway.register_agent(session_id=listener, name="orchestrator wf-1")
        listener_child_tool = SendMessageTool.build(
            gateway=gateway,
            policy=MessagingPolicy(
                self_id=child, parent_id=listener, children=lambda: [], launched_workflows=lambda: []
            ),
            self_id=child,
        )
        from src.agents.slo_agent.channel_delivery.send_tool import NOTE_RATE_LIMIT_INTERVAL

        await asyncio.sleep(NOTE_RATE_LIMIT_INTERVAL.total_seconds())
        listen = subprocess.Popen(
            [*command(session=listener), "--history", "5"],
            cwd=tmp_path,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            await follow_started(count=3)
            note_result = await listener_child_tool.ainvoke({"to": "parent", "text": "E501 fixed; ruff clean."})
            assert '"status": "sent"' in note_result or '"status":"sent"' in note_result
            await asyncio.sleep(1)
            await gateway.close_agent(session_id=listener, reason="session_closed")
            stdout, stderr = await asyncio.to_thread(listen.communicate, timeout=15)
            assert listen.returncode == 0, stderr
            note_lines = _line_indexes(lines=stdout.splitlines(), pattern=r"#\d+ note .*")
            assert len(note_lines) == 1, stdout
            assert re.fullmatch(
                r"#\d+ note lint-fixer \(child of wf-1\): E501 fixed; ruff clean\.",
                stdout.splitlines()[note_lines[0]],
            )
            assert "reply to " not in stdout and stdout.strip().endswith("closed")
            assert_reaped(count=3)
        finally:
            if listen.poll() is None:
                listen.kill()
                listen.wait(timeout=5)
    finally:
        await gateway.close()

    # Scripted timing and gap cases retain the real wire DAO shapes.
    view = ChannelMessageViewDAO(
        message_id=uuid4(),
        session_id=parent,
        message_index=5,
        message_type="prompt",
        message_contents="x",
        sender_id=uuid4(),
        sender_name="operator",
        recipient_id=parent,
        recipient_name="orchestrator wf-1",
        in_reply_to_id=None,
        channel_id=None,
        coalesce_key=None,
        sent_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
        accepted_at=None,
        forced_at=None,
        cancelled_at=None,
        cancel_reason=None,
    )
    send_line = ChannelSendResultDAO(status="queued", message=view, reply=None, error=None).model_dump_json()
    (tmp_path / "bin" / "slo").unlink()
    write_scripted_cli(
        bin_dir=tmp_path / "bin",
        argv_log=argv_log,
        scenario=ScriptedCliScenarioDAO(
            rules=[
                ScriptedCliRuleDAO(
                    argv_prefix=["channel", "send"], stdout_lines=[send_line], exit_code=0, hold_seconds=2
                ),
                ScriptedCliRuleDAO(
                    argv_prefix=["channel", "follow"], stdout_lines=[], exit_code=0, hold_seconds=20
                ),
            ]
        ),
    )
    deadline = await asyncio.to_thread(
        subprocess.run,
        command(prompt="x", deadline="2"),
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=12,
        check=False,
    )
    ended_at = time.time()
    assert deadline.returncode == 124
    logs = read_argv_log(argv_log=argv_log)
    assert logs[-1].argv[:2] == ["channel", "follow"] and logs[-1].logged_at - logs[-2].logged_at >= 1.5
    assert 1.5 <= ended_at - logs[-1].logged_at <= 7
    assert_reaped(count=4)
    (tmp_path / "bin" / "slo").unlink()
    (tmp_path / "bin" / "scenario.json").unlink()
    (tmp_path / "bin" / "scripted_slo.py").unlink()
    gap_view = view.model_copy(update={"message_index": 7})
    write_scripted_cli(
        bin_dir=tmp_path / "bin",
        argv_log=argv_log,
        scenario=ScriptedCliScenarioDAO(
            rules=[
                ScriptedCliRuleDAO(argv_prefix=["channel", "send"], stdout_lines=[send_line], exit_code=0),
                ScriptedCliRuleDAO(
                    argv_prefix=["channel", "follow"],
                    stdout_lines=[ChannelFollowMessageLineDAO(message=gap_view).model_dump_json()],
                    exit_code=0,
                    hold_seconds=5,
                ),
            ]
        ),
    )
    gap = await asyncio.to_thread(
        subprocess.run,
        command(prompt="x"),
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=12,
        check=False,
    )
    assert gap.returncode == 1 and "gap" in gap.stdout
    assert_reaped(count=5)
    for entry in read_argv_log(argv_log=argv_log):
        assert_registered_command(argv=entry.argv)


async def test_outcome_watch_reports_replied_cancelled_and_unknown_once(
    tmp_path: Path, isolated_slo_home: Path
) -> None:
    """A9: a read-only report classifies four real invocation states without workers."""
    from datetime import datetime, timedelta, timezone
    from src.agents.slo_agent.channel_delivery.reply_writer import ReplyWriter
    from src.agents.slo_agent.channel_delivery.turn_runner import TurnOutcomeDAO
    from src.channels.gateway import ChannelGateway
    from src.schedules.channel_delivery import ScheduleChannelSender
    from src.schedules.dao import IntervalTriggerDAO, NewScheduleDAO, ScheduleInvocationDAO
    from src.schedules.database import ScheduleDatabase
    from src.schedules.deliver_app_service import DeliverScheduleInvocationAppService
    from src.schedules.invocation_repository import ScheduleInvocationRepository
    from src.schedules.outcome_reconciler import InvocationOutcomeReconciler
    from src.schedules.repository import ScheduleRepository
    from src.schedules.service import ScheduleService
    from tests.schedules.test_trigger_journey import ScriptedFreshRunner
    from tests.schedules.worker_processes import live_worker_pids

    scripts = _examples(tmp_path=tmp_path)
    argv_log = tmp_path / "argv.jsonl"
    write_cli_wrapper(bin_dir=tmp_path / "bin", argv_log=argv_log)
    env = _env(tmp_path=tmp_path, isolated_slo_home=isolated_slo_home)
    gateway = ChannelGateway.at_default_path()
    await gateway.open()
    target = uuid4()
    database = ScheduleDatabase(db_path=tmp_path / "schedules" / "schedules.db")
    invocations = ScheduleInvocationRepository()
    service = ScheduleService(
        database=database, schedules=ScheduleRepository(), invocations=invocations, session_history=None
    )
    t0 = (datetime.now(timezone.utc) - timedelta(minutes=10)).replace(microsecond=0)
    try:
        await gateway.register_agent(session_id=target, name="target", durable_inbox=True)
        schedule = await service.create(
            new_schedule=NewScheduleDAO(
                name="Watch",
                prompt="Check the build",
                trigger=IntervalTriggerDAO(every_seconds=86400),
                session_mode="continuous",
                session_reference=str(target),
                coalescing_mode="latest_by_key",
                coalescing_key="watch",
            ),
            now=t0,
        )
        deliver = DeliverScheduleInvocationAppService(
            database=database,
            schedules=service,
            invocations=invocations,
            sender=ScheduleChannelSender(gateway=gateway),
            fresh_runs=ScriptedFreshRunner(),
            now_provider=lambda: t0,
        )
        first = await service.trigger_now(reference="Watch", now=t0 + timedelta(seconds=1))
        second = await service.trigger_now(reference="Watch", now=t0 + timedelta(seconds=2))
        for invocation in (first, second):
            delivered = await deliver.invoke(invocation_id=invocation.id, now=invocation.due_at)
            assert delivered.status == "delivered"
        answered = await gateway.find_message(message_id=second.id)
        assert answered is not None
        await gateway.accept(message_id=second.id)
        await ReplyWriter(gateway=gateway).write(
            request=answered, outcome=TurnOutcomeDAO(status="completed", final_text="done")
        )
        missing = ScheduleInvocationDAO(
            id=uuid4(),
            schedule_id=schedule.id,
            due_at=t0 + timedelta(seconds=3),
            status="pending",
            created_at=t0 + timedelta(seconds=3),
        )
        async with database.transaction() as transaction:
            await invocations.insert_pending(invocation=missing, transaction=transaction)
        async with database.transaction() as transaction:
            await invocations.mark_delivered(
                invocation_id=missing.id,
                channel_message_id=missing.id,
                delivered_at=missing.due_at,
                recipient_session_id=str(target),
                transaction=transaction,
            )
        unfinished = await service.trigger_now(reference="Watch", now=t0 + timedelta(seconds=4))
        await deliver.invoke(invocation_id=unfinished.id, now=unfinished.due_at)
        await InvocationOutcomeReconciler(
            database=database, gateway=gateway, invocations=invocations
        ).reconcile(now=datetime.now(timezone.utc), limit=50)
        state_file = tmp_path / "ack.json"
        base = [
            sys.executable,
            "-I",
            str(scripts["schedule-outcome-watch"]),
            "--schedule",
            "Watch",
            "--state-file",
            str(state_file),
        ]

        def execute(*, more: list[str]) -> subprocess.CompletedProcess[str]:
            """Drive the extracted watcher through the real read-only report CLI."""
            return subprocess.run(
                [*base, *more], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=35, check=False
            )

        initial = await asyncio.to_thread(execute, more=[])
        assert initial.returncode == 0, initial.stderr
        report = json.loads(initial.stdout)
        assert {row["id"]: row["outcome"] for row in report["new_outcomes"]} == {
            str(first.id): "cancelled",
            str(second.id): "replied",
            str(missing.id): "outcome_unknown",
        }
        assert report["unfinished"] == [str(unfinished.id)]
        assert (
            next(row for row in report["new_outcomes"] if row["id"] == str(first.id))["cancel_reason"]
            == "superseded"
        )
        ack = await asyncio.to_thread(
            execute, more=["--acknowledge", str(first.id), str(second.id), str(missing.id)]
        )
        assert ack.returncode == 0 and ack.stdout.strip() == "3"
        again = await asyncio.to_thread(execute, more=[])
        assert again.returncode == 0 and json.loads(again.stdout)["new_outcomes"] == []
        assert json.loads(again.stdout)["unfinished"] == [str(unfinished.id)]
        assert not (tmp_path / "ack.json.tmp").exists()
        assert all(entry.argv[:2] == ["schedule", "report"] for entry in read_argv_log(argv_log=argv_log))
        assert live_worker_pids(schedules_dir=tmp_path / "schedules") == []
    finally:
        await service.close()
        await gateway.close()
