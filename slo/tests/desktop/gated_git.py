"""Build a bounded Git wrapper for real helper process journeys."""

from pathlib import Path
import shlex
import sys
from typing import Literal

from pydantic import BaseModel


class GatedGit(BaseModel):
    """Paths controlling and observing a wrapper invocation."""

    path: Path
    gate_file: Path
    pid_log: Path

    def recorded_descendants(self) -> list[int]:
        """Return explicitly recorded children of the worktree-add wrapper."""
        if not self.pid_log.exists():
            return []
        return [int(line.split(":", 1)[1]) for line in self.pid_log.read_text().splitlines() if line.startswith("descendant:")]

    def open_gate(self) -> None:
        """Release a held worktree add."""
        self.gate_file.touch()

    def recorded_pids(self) -> list[int]:
        """Return the process IDs recorded so far."""
        if not self.pid_log.exists():
            return []
        return [int(line) for line in self.pid_log.read_text().splitlines() if line.isdigit()]


def write_gated_git(*, directory: Path, real_git: Path, mode: Literal["pass", "hold_before_add", "hang_after_add", "hold_before_guard"]) -> GatedGit:
    """Write an executable wrapper whose paths do not depend on inherited environment."""
    result = GatedGit(path=directory / "gated-git", gate_file=directory / "git-gate", pid_log=directory / "git-pids")
    git = shlex.quote(str(real_git))
    gate = shlex.quote(str(result.gate_file))
    log = shlex.quote(str(result.pid_log))
    python = shlex.quote(sys.executable)
    child = shlex.quote("import os, signal, sys, time\n"
                        "def stop(signum, frame):\n"
                        "    with open(sys.argv[1], 'a') as log: log.write('descendant_signal:' + str(signum) + '\\n')\n"
                        "    sys.exit(0)\n"
                        "signal.signal(signal.SIGTERM, stop)\n"
                        "signal.signal(signal.SIGINT, stop)\n"
                        "with open(sys.argv[1], 'a') as log: log.write('descendant_ready\\n')\n"
                        "time.sleep(30)\n")
    script = f'''#!/bin/sh
 echo "$$" >> {log}
 if [ {shlex.quote(mode)} = hold_before_guard ] && [ "$3" = show-ref ]; then
   echo guard_holding >> {log}
   count=0
   while [ ! -e {gate} ]; do
     [ "$count" -ge 600 ] && exit 97
     sleep 0.05
     count=$((count + 1))
   done
 fi
 if [ "$3" = worktree ] && [ "$4" = add ]; then
   {python} -c {child} {log} &
   descendant=$!
   echo "descendant:$descendant" >> {log}
   while ! grep -q descendant_ready {log}; do sleep 0.01; done
   trap 'wait "$descendant" 2>/dev/null; exit 143' TERM INT
   if [ {shlex.quote(mode)} = hold_before_add ]; then
     echo holding >> {log}
     count=0
     while [ ! -e {gate} ]; do
       [ "$count" -ge 600 ] && exit 97
       sleep 0.05
       count=$((count + 1))
     done
   elif [ {shlex.quote(mode)} = hang_after_add ]; then
     {git} "$@" || exit $?
     echo created >> {log}
     wait "$descendant"
     exit 97
   fi
   kill "$descendant" 2>/dev/null
   wait "$descendant" 2>/dev/null
 fi
 exec {git} "$@"
'''
    result.path.write_text(script, encoding="utf-8")
    result.path.chmod(0o755)
    return result
