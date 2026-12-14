"""Install a pinned language server from the node's shipped catalog."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Protocol, Self, get_args

from pydantic import BaseModel, ConfigDict, model_validator

from src.desktop.language_servers.catalog import INSTALL_MANIFEST_NAME, LanguageServerCatalog
from src.desktop.language_servers.dao import InstallManifestDAO, LanguageServerId, LanguageServerLanguage
from src.desktop.language_servers.step_runner import (
    INSTALL_STEP_TIMEOUT_SECONDS,
    StepResultDAO,
    StepRunner,
    bounded_install_line,
)

InstallFailureCode = Literal["prerequisite_missing", "step_failed", "step_timed_out", "step_spawn_failed"]


class InstallOutcomeDAO(BaseModel):
    """Terminal install result; cancellation is never a finished wire frame."""

    model_config = ConfigDict(frozen=True)
    outcome: Literal["succeeded", "failed", "cancelled"]
    message: str | None
    failure_code: InstallFailureCode | None = None

    @model_validator(mode="after")
    def validate_failure_code(self) -> Self:
        if (self.failure_code is not None) != (self.outcome == "failed"):
            raise ValueError("Exactly failed installs must have a failure code.")
        return self


class InstallReport(Protocol):
    """Progress and a single terminal result, with no terminal report on cancellation."""

    async def progress(self, *, line: str) -> None: ...

    async def finish(self, *, outcome: InstallOutcomeDAO) -> None: ...


class LanguageServerInstaller:
    """Own the install directory and write its completion record last."""

    def __init__(
        self,
        *,
        catalog: LanguageServerCatalog,
        runner: StepRunner,
        which: Callable[[str], str | None] = shutil.which,
    ) -> None:
        self._catalog = catalog
        self._runner = runner
        self._which = which

    async def install(
        self,
        *,
        server_id: LanguageServerId,
        report: InstallReport,
        cancelled: asyncio.Event,
    ) -> InstallOutcomeDAO:
        """Install under the caller's lock, reporting a result only for non-cancelled runs."""

        async def progress(line: str) -> None:
            with suppress(OSError):
                await report.progress(line=line)

        if cancelled.is_set():
            return InstallOutcomeDAO(outcome="cancelled", message=None)
        outcome = await self._install(server_id=server_id, progress=progress, cancelled=cancelled)
        if outcome.outcome != "cancelled":
            with suppress(OSError):
                await report.finish(outcome=outcome)
        return outcome

    async def _install(
        self,
        *,
        server_id: LanguageServerId,
        progress: Callable[[str], Awaitable[None]],
        cancelled: asyncio.Event,
    ) -> InstallOutcomeDAO:
        entries = (
            self._catalog.server_for(language=language) for language in get_args(LanguageServerLanguage)
        )
        entry = next(entry for entry in entries if entry.server_id == server_id)
        for executable in entry.requires:
            if self._which(executable) is None:
                return InstallOutcomeDAO(
                    outcome="failed",
                    failure_code="prerequisite_missing",
                    message=f"{server_id} needs {executable} on this node's PATH.",
                )
        if self._catalog.is_managed_ready(server_id=server_id):
            return InstallOutcomeDAO(outcome="succeeded", message="Already installed.")
        directory = self._catalog.install_dir(server_id=server_id)
        complete = False
        try:
            await asyncio.to_thread(_recreate_install_dir, directory=directory)
            for number, step in enumerate(self._catalog.install_plan(server_id=server_id).steps, start=1):
                if cancelled.is_set():
                    return InstallOutcomeDAO(outcome="cancelled", message=None)
                await progress(bounded_install_line(line=f"$ {step.display}"))
                result = await self._runner.run(
                    argv=step.argv,
                    environment=step.environment,
                    on_line=progress,
                    cancelled=cancelled,
                    timeout_seconds=INSTALL_STEP_TIMEOUT_SECONDS,
                )
                if cancelled.is_set():
                    return InstallOutcomeDAO(outcome="cancelled", message=None)
                if (failure := _step_failure(number=number, result=result)) is not None:
                    return failure
            _write_manifest(
                directory=directory,
                manifest=InstallManifestDAO(
                    server_id=server_id,
                    version=entry.pinned_version,
                    installed_at=datetime.now(timezone.utc),
                ),
            )
            complete = True
            return InstallOutcomeDAO(outcome="succeeded", message=None)
        except OSError:
            return InstallOutcomeDAO(
                outcome="failed",
                message="Could not write the installation on this node.",
                failure_code="step_failed",
            )
        finally:
            if not complete:
                with suppress(OSError):
                    await asyncio.to_thread(_remove_install_dir, directory=directory)


def _step_failure(*, number: int, result: StepResultDAO) -> InstallOutcomeDAO | None:
    match result.ending:
        case "cancelled":
            return InstallOutcomeDAO(outcome="cancelled", message=None)
        case "timed_out":
            return InstallOutcomeDAO(
                outcome="failed",
                failure_code="step_timed_out",
                message=f"Step {number} did not finish within 15 minutes.",
            )
        case "spawn_failed":
            return InstallOutcomeDAO(
                outcome="failed",
                failure_code="step_spawn_failed",
                message=f"Step {number} could not start (errno {result.spawn_errno}).",
            )
        case "exited":
            if result.returncode == 0:
                return None
            return InstallOutcomeDAO(
                outcome="failed",
                failure_code="step_failed",
                message=f"Step {number} failed with exit code {result.returncode}.",
            )


def _remove_install_dir(*, directory: Path) -> None:
    if directory.is_symlink() or directory.is_file():
        directory.unlink()
    else:
        with suppress(FileNotFoundError):
            shutil.rmtree(directory)


def _recreate_install_dir(*, directory: Path) -> None:
    _remove_install_dir(directory=directory)
    directory.mkdir(parents=True)


def _write_manifest(*, directory: Path, manifest: InstallManifestDAO) -> None:
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as pending:
        pending.write(manifest.model_dump_json().encode("utf-8"))
    try:
        os.replace(pending.name, directory / INSTALL_MANIFEST_NAME)
    finally:
        Path(pending.name).unlink(missing_ok=True)
