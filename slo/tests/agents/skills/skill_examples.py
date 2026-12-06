"""Extraction and disposable CLI executables for authored skill journeys."""

from __future__ import annotations

import re
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path
from textwrap import dedent
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from typer.testing import CliRunner

from src.cli.app import app


class RunnableExampleDAO(BaseModel):
    """One marked, executable skill example."""

    slug: str = Field(description="Stable example name.")
    language: Literal["python", "sh"] = Field(description="Interpreter language.")
    source: str = Field(description="Source inside the fenced block.")


class ArgvLogEntryDAO(BaseModel):
    """One start of a disposable CLI process."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    pid: int = Field(description="Process ID.")
    argv: list[str] = Field(description="CLI arguments.")
    logged_at: float = Field(description="Wall-clock start time.")


class ScriptedCliRuleDAO(BaseModel):
    """One deterministic CLI reply for timing-only tests."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    argv_prefix: list[str] = Field(min_length=1, description="Leading arguments to match.")
    stdout_lines: list[str] = Field(description="Lines printed to standard output.")
    exit_code: int = Field(ge=0, le=255, description="Process exit code.")
    hold_seconds: float = Field(default=0, ge=0, le=30, description="Delay after output.")


class ScriptedCliScenarioDAO(BaseModel):
    """Ordered rules for a temporary CLI executable."""

    rules: list[ScriptedCliRuleDAO] = Field(min_length=1, description="First matching rule wins.")


def runnable_examples(*, text: str) -> dict[str, RunnableExampleDAO]:
    """Extract marked Python and shell examples, rejecting duplicate slugs."""
    examples: dict[str, RunnableExampleDAO] = {}
    pattern = r"<!-- runnable-example: ([a-z0-9-]+) -->\n```(python|sh)\n(.*?)\n```"
    for slug, language, source in re.findall(pattern, text, flags=re.DOTALL):
        assert slug not in examples, f"duplicate example: {slug}"
        examples[slug] = RunnableExampleDAO(slug=slug, language=language, source=source)
    return examples


def fenced_cli_commands(*, text: str, command_prefix: str) -> list[str]:
    """Collect shell commands, joining backslash continuations in document order."""
    commands: list[str] = []
    for block in re.findall(r"```sh\n(.*?)```", text, flags=re.DOTALL):
        pending = ""
        for raw_line in block.splitlines():
            line = raw_line.rstrip()
            if line.endswith("\\"):
                pending += line[:-1].rstrip() + " "
                continue
            command = pending + line
            pending = ""
            if command.startswith(command_prefix):
                commands.append(command)
        if pending.startswith(command_prefix):
            commands.append(pending)
    return commands


def assert_registered_command(*, argv: Sequence[str]) -> None:
    """Check the real Typer verb and options up to the positional delimiter."""
    assert len(argv) >= 2 and argv[0] in {"channel", "schedule"}
    result = CliRunner().invoke(app, [argv[0], argv[1], "--help"])
    assert result.exit_code == 0, f"unregistered CLI verb: {argv[:2]}"
    for token in argv[2:]:
        if token == "--":
            break
        if token.startswith("--"):
            assert token.split("=", 1)[0] in result.output, f"unknown flag {token}: {argv}"


def _assert_temporary_paths(*, bin_dir: Path, argv_log: Path) -> None:
    """Reject writes outside the per-test tmp_path before creating an executable."""
    root = bin_dir.parent.resolve()
    # Serial runs nest tmp_path in pytest-of-<user>/pytest-<n>/; xdist adds popen-gw<n>/.
    assert root.name.startswith("test_"), root
    assert any(parent.name.startswith("pytest-of-") for parent in root.parents), root
    assert bin_dir.resolve().is_relative_to(root)
    assert argv_log.resolve().is_relative_to(root)
    assert not (bin_dir / "slo").exists()


def _write_executable(*, bin_dir: Path, source: str) -> Path:
    """Create a new regular executable inside a validated temporary bin directory."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    executable = bin_dir / "slo"
    with executable.open("x", encoding="utf-8") as stream:
        stream.write(source)
    executable.chmod(0o755)
    return executable


def write_cli_wrapper(*, bin_dir: Path, argv_log: Path) -> Path:
    """Log argv and exec this checkout's real CLI from a disposable PATH prefix."""
    _assert_temporary_paths(bin_dir=bin_dir, argv_log=argv_log)
    logger = (
        "import json,sys,time,os; "
        "f=open(sys.argv[1],'a'); "
        "f.write(json.dumps(dict(pid=os.getpid(),argv=sys.argv[2:],logged_at=time.time()))+'\\n'); f.close()"
    )
    source = f"""#!/bin/sh
"{sys.executable}" -I -c {shlex.quote(logger)} {shlex.quote(str(argv_log))} "$@"
exec "{sys.executable}" -m src.cli "$@"
"""
    return _write_executable(bin_dir=bin_dir, source=source)


def read_argv_log(*, argv_log: Path) -> list[ArgvLogEntryDAO]:
    """Read starts recorded by a disposable CLI wrapper; absence means no starts."""
    if not argv_log.exists():
        return []
    return [
        ArgvLogEntryDAO.model_validate_json(line)
        for line in argv_log.read_text(encoding="utf-8").splitlines()
    ]


_SCRIPTED_CLI = dedent("""\
    import json
    import os
    import sys
    import time

    log_path, scenario_path, *argv = sys.argv[1:]
    with open(log_path, "a", encoding="utf-8") as log:
        log.write(json.dumps({"pid": os.getpid(), "argv": argv, "logged_at": time.time()}) + "\\n")
    with open(scenario_path, encoding="utf-8") as source:
        scenario = json.load(source)
    for rule in scenario["rules"]:
        prefix = rule["argv_prefix"]
        if argv[:len(prefix)] != prefix:
            continue
        for line in rule["stdout_lines"]:
            print(line, flush=True)
        time.sleep(rule["hold_seconds"])
        sys.exit(rule["exit_code"])
    print("unscripted argv", file=sys.stderr)
    sys.exit(2)
""")


def write_scripted_cli(*, bin_dir: Path, argv_log: Path, scenario: ScriptedCliScenarioDAO) -> Path:
    """Create an isolated deterministic CLI for the two unproducible follow timings."""
    _assert_temporary_paths(bin_dir=bin_dir, argv_log=argv_log)
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "scripted_slo.py"
    scenario_path = bin_dir / "scenario.json"
    with script.open("x", encoding="utf-8") as stream:
        stream.write(_SCRIPTED_CLI)
    with scenario_path.open("x", encoding="utf-8") as stream:
        stream.write(scenario.model_dump_json())
    source = f'#!/bin/sh\nexec "{sys.executable}" -I "{script}" ' f'"{argv_log}" "{scenario_path}" "$@"\n'
    return _write_executable(bin_dir=bin_dir, source=source)
