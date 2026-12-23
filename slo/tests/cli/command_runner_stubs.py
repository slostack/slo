"""Scripted ``CommandRunner`` for tests of the pipx-from-git paths."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Mapping, Sequence

from src.cli.pipx_git_install import CompletedCommand

TAGS_V010: str = "abc\trefs/tags/v0.1.0\n"

ScriptedAnswer = CompletedCommand | Exception


@dataclass(frozen=True)
class RecordedCommand:
    """One program run the stub was asked for."""

    args: tuple[str, ...]
    env: dict[str, str]
    capture_output: bool
    timeout_seconds: float | None


class ScriptedCommandRunner:
    """Answers each command by its first two words; the last answer for a key repeats."""

    def __init__(
        self,
        *,
        answers: Mapping[tuple[str, str], Sequence[ScriptedAnswer]],
        programs: Mapping[str, str],
        journal: list[str] | None = None,
    ) -> None:
        self.answers: dict[tuple[str, str], list[ScriptedAnswer]] = {
            key: list(sequence) for key, sequence in answers.items()
        }
        self.programs: Mapping[str, str] = programs
        self.journal: list[str] = journal if journal is not None else []
        self.calls: list[RecordedCommand] = []

    def run(
        self,
        *,
        args: Sequence[str],
        env: Mapping[str, str],
        capture_output: bool,
        timeout_seconds: float | None,
    ) -> CompletedCommand:
        """Record the call and return (or raise) the scripted answer; unscripted keys raise KeyError."""
        self.calls.append(
            RecordedCommand(
                args=tuple(args),
                env=dict(env),
                capture_output=capture_output,
                timeout_seconds=timeout_seconds,
            )
        )
        key: tuple[str, str] = (args[0], args[1])
        self.journal.append(f"{key[0]} {key[1]}")
        queue: list[ScriptedAnswer] = self.answers[key]
        answer: ScriptedAnswer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def which(self, *, program: str) -> str | None:
        """Return the scripted PATH entry, or None."""
        return self.programs.get(program)

    def commands(self, *, program: str, subcommand: str) -> list[RecordedCommand]:
        """Return the recorded calls of ``program subcommand``."""
        return [call for call in self.calls if call.args[:2] == (program, subcommand)]


def ok(*, stdout: str = "") -> CompletedCommand:
    """A successful run."""
    return CompletedCommand(returncode=0, stdout=stdout)


def failed(*, returncode: int) -> CompletedCommand:
    """A run that exited non-zero."""
    return CompletedCommand(returncode=returncode, stdout="")


def pipx_list_json(*, versions: Mapping[str, str]) -> str:
    """Build the ``pipx list --json`` document for package -> version pairs."""
    venvs: dict[str, object] = {
        package: {"metadata": {"main_package": {"package": package, "package_version": version}}}
        for package, version in versions.items()
    }
    return json.dumps({"pipx_spec_version": "0.1", "venvs": venvs})
