"""Installer decisions with a recording runner, plus real cancellation cleanup."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from errno import ENOENT
from pathlib import Path
from typing import Literal

import pytest

from src.desktop.language_servers.catalog import LanguageServerCatalog
from src.desktop.language_servers.installer import InstallOutcomeDAO, LanguageServerInstaller
from src.desktop.language_servers.step_runner import StepResultDAO, SubprocessStepRunner
from tests.desktop.language_servers.conftest import LSP_HANG_GUARD_SECONDS, wait_for_condition, wait_for_pid
from tests.desktop.language_servers.process_probe import assert_all_gone


class RecordingReport:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.finished: list[InstallOutcomeDAO] = []

    async def progress(self, *, line: str) -> None:
        self.lines.append(line)

    async def finish(self, *, outcome: InstallOutcomeDAO) -> None:
        self.finished.append(outcome)


class BrokenPipeInstallReport(RecordingReport):
    """Record attempted writes to a report whose reader went away."""

    async def progress(self, *, line: str) -> None:
        """Record the progress write before it fails."""
        await super().progress(line=line)
        raise BrokenPipeError

    async def finish(self, *, outcome: InstallOutcomeDAO) -> None:
        """Record the terminal write before it fails."""
        await super().finish(outcome=outcome)
        raise BrokenPipeError


class RecordingStepRunner:
    def __init__(self, *, install_dir: Path, results: list[StepResultDAO], binary: Path) -> None:
        self.install_dir = install_dir
        self.results = results
        self.binary = binary
        self.calls: list[tuple[list[str], Mapping[str, str]]] = []

    async def run(
        self,
        *,
        argv: list[str],
        environment: Mapping[str, str],
        on_line: Callable[[str], Awaitable[None]],
        cancelled: asyncio.Event,
        timeout_seconds: float,
    ) -> StepResultDAO:
        assert not (self.install_dir / "install.json").exists()
        self.calls.append((argv, environment))
        result = self.results[len(self.calls) - 1]
        if len(self.calls) == len(self.results) and result.ending == "exited" and result.returncode == 0:
            self.binary.parent.mkdir(parents=True, exist_ok=True)
            self.binary.write_text("#!/bin/sh\nexit 0\n")
            self.binary.chmod(0o755)
        await on_line(f"output {len(self.calls)}")
        return result


@pytest.mark.parametrize(
    argnames="case",
    argvalues=[
        "success",
        "step-2-fails",
        "step-timed-out",
        "step-spawn-failed",
        "report-write-fails",
        "cancelled",
        "no-go",
        "already-installed",
        "removed",
        "chmod-x",
    ],
)
async def test_a25_install_order_outcome_manifest_and_repair(
    case: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """07.a.3 §5.5.3 lines 506–514: install endings and best-effort report writes."""
    server: Literal["gopls", "basedpyright"] = "gopls" if case == "no-go" else "basedpyright"
    monkeypatch.setenv("PATH", "")
    catalog = LanguageServerCatalog.for_this_process()
    install_dir = catalog.install_dir(server_id=server)
    manifest = install_dir / "install.json"
    binary = install_dir / "venv/bin/basedpyright-langserver"
    if case in {"already-installed", "removed", "chmod-x"}:
        binary.parent.mkdir(parents=True)
        manifest.write_text(
            '{"server_id":"basedpyright","version":"1.40.2","installed_at":"2026-01-01T00:00:00Z"}'
        )
        if case != "removed":
            binary.touch()
            binary.chmod(0o755 if case == "already-installed" else 0o644)
    exited: StepResultDAO = StepResultDAO(ending="exited", returncode=0)
    results: list[StepResultDAO] = {
        "step-2-fails": [exited, StepResultDAO(ending="exited", returncode=17)],
        "step-timed-out": [StepResultDAO(ending="timed_out", returncode=-15), exited],
        "step-spawn-failed": [
            StepResultDAO(ending="spawn_failed", returncode=None, spawn_errno=ENOENT),
            exited,
        ],
        "cancelled": [StepResultDAO(ending="cancelled", returncode=-15), exited],
    }.get(case, [exited, exited])
    runner: RecordingStepRunner = RecordingStepRunner(install_dir=install_dir, results=results, binary=binary)
    report: RecordingReport = BrokenPipeInstallReport() if case == "report-write-fails" else RecordingReport()
    outcome = await LanguageServerInstaller(catalog=catalog, runner=runner).install(
        server_id=server,
        report=report,
        cancelled=asyncio.Event(),
    )
    expected = {
        "step-2-fails": ("failed", "step_failed", "Step 2 failed with exit code 17.", 2),
        "step-timed-out": ("failed", "step_timed_out", "Step 1 did not finish within 15 minutes.", 1),
        "step-spawn-failed": ("failed", "step_spawn_failed", f"Step 1 could not start (errno {ENOENT}).", 1),
        "cancelled": ("cancelled", None, None, 1),
        "no-go": ("failed", "prerequisite_missing", "gopls needs go on this node's PATH.", 0),
        "already-installed": ("succeeded", None, "Already installed.", 0),
    }.get(case, ("succeeded", None, None, 2))
    assert (outcome.outcome, outcome.failure_code, outcome.message, len(runner.calls)) == expected
    steps = catalog.install_plan(server_id=server).steps[: expected[3]]
    assert runner.calls == [(step.argv, step.environment) for step in steps]
    assert report.lines == [
        line for i, step in enumerate(steps, 1) for line in (f"$ {step.display}", f"output {i}")
    ]
    assert report.finished == ([] if case == "cancelled" else [outcome])
    if outcome.outcome == "succeeded":
        assert manifest.exists() and binary.is_file()
        assert catalog.status().servers[0].source == "managed"
    else:
        assert not install_dir.exists()


async def test_a25_real_step_cancellation_removes_folder_and_group(
    fake_pid_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancel a running install step and verify the installer completes cleanup."""
    monkeypatch.setenv(name="FAKE_STEP_MODE", value="ignore-term-with-grandchild")
    catalog: LanguageServerCatalog = LanguageServerCatalog.for_this_process()
    directory: Path = catalog.install_dir(server_id="gopls")
    runner: SubprocessStepRunner = SubprocessStepRunner(cwd=directory.parent)
    report: RecordingReport = RecordingReport()
    cancelled: asyncio.Event = asyncio.Event()
    task: asyncio.Task[InstallOutcomeDAO] = asyncio.create_task(
        coro=LanguageServerInstaller(catalog=catalog, runner=runner).install(
            server_id="gopls",
            report=report,
            cancelled=cancelled,
        )
    )
    try:
        pids: list[int] = [
            await wait_for_pid(path=fake_pid_dir / name) for name in ("step.pid", "grandchild.pid")
        ]
        await wait_for_condition(
            description="the install step's cancellation readiness line",
            predicate=lambda: "Waiting for cancellation" in report.lines or task.done(),
        )
        assert not task.done(), "Install must run the real step until cancelled"
        assert not (directory / "install.json").exists()
    finally:
        cancelled.set()
        async with asyncio.timeout(delay=LSP_HANG_GUARD_SECONDS):
            outcome: InstallOutcomeDAO = await task
    assert outcome.outcome == "cancelled"
    assert not directory.exists()
    assert report.finished == []
    assert report.lines == [
        "$ " + catalog.install_plan(server_id="gopls").steps[0].display,
        "Waiting for cancellation",
    ]
    assert_all_gone(pids=pids, within_seconds=LSP_HANG_GUARD_SECONDS)


@pytest.mark.parametrize(argnames="ending", argvalues=["timed_out", "spawn_failed"])
async def test_a25_real_step_reports_timeout_or_missing_executable(
    ending: str, fake_pid_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """07.a.3 §5.5.3 lines 519–524: a missing executable fails to spawn; timeout joins the group."""
    monkeypatch.setenv(name="FAKE_STEP_MODE", value="ignore-term-with-grandchild")
    argv: list[str] = (
        ["go", "install", "golang.org/x/tools/gopls@v0.24.0"]
        if ending == "timed_out"
        else [str(tmp_path / "missing-executable")]
    )
    report: RecordingReport = RecordingReport()
    runner: SubprocessStepRunner = SubprocessStepRunner(cwd=tmp_path)

    async def record_line(line: str) -> None:
        """Record one line from the runner's positional callback."""
        await report.progress(line=line)

    step_result: StepResultDAO = await asyncio.wait_for(
        fut=runner.run(
            argv=argv,
            environment={"GOBIN": str(tmp_path / "bin")},
            on_line=record_line,
            cancelled=asyncio.Event(),
            timeout_seconds=1.5,
        ),
        timeout=6,
    )
    assert step_result.ending == ending
    if ending == "spawn_failed":
        assert step_result.returncode is None
        assert step_result.spawn_errno == ENOENT
        assert report.lines == []
        assert not list(fake_pid_dir.iterdir())
        return
    assert report.lines == ["Waiting for cancellation"]
    pids: list[int] = [int((fake_pid_dir / name).read_text()) for name in ("step.pid", "grandchild.pid")]
    assert_all_gone(pids=pids, within_seconds=0.2)


async def test_a43_zero_exit_code_does_not_override_cancelled_ending() -> None:
    catalog = LanguageServerCatalog.for_this_process()
    directory = catalog.install_dir(server_id="basedpyright")
    runner = RecordingStepRunner(
        install_dir=directory,
        binary=directory / "unused",
        results=[
            StepResultDAO(ending="cancelled", returncode=0),
        ],
    )
    report = RecordingReport()
    outcome = await LanguageServerInstaller(catalog=catalog, runner=runner).install(
        server_id="basedpyright",
        report=report,
        cancelled=asyncio.Event(),
    )
    assert outcome.outcome == "cancelled"
    assert len(runner.calls) == 1
    assert not directory.exists()
    assert report.finished == []
