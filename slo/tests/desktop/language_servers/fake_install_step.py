"""Fake Go installer for the shipped gopls plan, without network access."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


def publish_pid(*, directory: Path, name: str, suffix: str = "pid") -> None:
    """Publish our PID atomically as a readiness or group-ownership marker."""
    pending: Path = directory / f"{name}.tmp"
    pending.write_text(str(os.getpid()))
    pending.replace(directory / f"{name}.{suffix}")


def install_binary() -> None:
    binary = Path(os.environ["GOBIN"]) / "gopls"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)


def report_go_environment() -> int:
    """Answer only the shaped discovery call, with bounded-probe failure modes."""
    assert sys.argv[1:] == ["env", "GOROOT", "GOMODCACHE"]
    observed: Path = Path(os.environ["FAKE_GO_OBSERVED"])
    with observed.open("a") as log:
        log.write(
            json.dumps(
                {
                    "argv": sys.argv[1:],
                    "cwd": str(Path.cwd()),
                    "cwd_entries": sorted(entry.name for entry in Path.cwd().iterdir()),
                    "stdin_eof": sys.stdin.read(1) == "",
                    **{name: os.environ.get(name) for name in ("PATH", "GOTOOLCHAIN", "GOWORK", "GOFLAGS")},
                }
            )
            + "\n"
        )
    mode: str = os.environ.get("FAKE_GO_MODE", "normal")
    if mode == "fail":
        print(os.environ["GOROOT"], file=sys.stderr)
        return 7
    if mode in {"flood", "stderr-flood"}:
        stream = sys.stdout if mode == "flood" else sys.stderr
        while True:
            stream.write(os.environ["GOROOT"] * 1024)
            stream.flush()
    if mode == "timeout":
        time.sleep(20)
    if mode == "non-utf8":
        sys.stdout.buffer.write(b"\xff\n")
        return 0
    print("relative" if mode == "relative" else os.environ["GOROOT"])
    print(os.environ["GOMODCACHE"])
    if mode == "extra-line":
        print("unexpected")
    return 0


def main() -> int:
    if sys.argv[1:2] == ["env"]:
        return report_go_environment()
    directory = Path(os.environ["FAKE_STEP_PID_DIR"])
    if sys.argv[1:] == ["--grandchild"]:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        publish_pid(directory=directory, name="grandchild")
        while True:
            signal.pause()
    assert sys.argv[1:] == ["install", "golang.org/x/tools/gopls@v0.24.0"]
    mode = os.environ.get("FAKE_STEP_MODE", "succeed")
    if mode == "ignore-term-with-grandchild":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if os.getpid() == os.getpgrp():
        # Publish the group before spawning; step.pid is the later readiness event.
        publish_pid(directory=directory, name="step", suffix="pgid")
    if mode in {"ignore-term-with-grandchild", "leader-exits-leaving-grandchild"}:
        subprocess.Popen(args=[sys.executable, __file__, "--grandchild"])
        while not (directory / "grandchild.pid").exists():
            time.sleep(0.01)
    publish_pid(directory=directory, name="step")
    if mode == "ignore-term-with-grandchild":
        print("Waiting for cancellation", flush=True)
        while True:
            signal.pause()
    if mode == "sleep-with-output":
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
        while True:
            print("Still installing", flush=True)
            time.sleep(0.2)
    if mode == "fail":
        return 7
    if mode == "progress-both-streams":
        with (directory / "sent.jsonl").open("w") as sent:
            for stream, line in [
                (sys.stdout, "stdout one"),
                (sys.stderr, "stderr two"),
                (sys.stdout, "y" * 4096),
                (sys.stdout, "x" * 10_000),
                (sys.stderr, "stderr four"),
            ]:
                sent.write(json.dumps({"line": line, "at": time.monotonic()}) + "\n")
                sent.flush()
                print(line, file=stream, flush=True)
                time.sleep(0.03)
    install_binary()
    if mode == "leader-exits-leaving-grandchild":
        (directory / "leader-exiting").write_text(str(time.monotonic()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
