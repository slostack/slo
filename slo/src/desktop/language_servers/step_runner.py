"""Run one owned install step and stream its output."""

from __future__ import annotations

import asyncio
import codecs
import os
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Final, Literal, Protocol

from pydantic import BaseModel, ConfigDict

from src.desktop.language_servers.owned_process_group import OWNED_GROUP_TERM_GRACE_SECONDS, OwnedProcessGroup

INSTALL_STEP_TIMEOUT_SECONDS: Final[float] = 900.0
STEP_OUTPUT_DRAIN_SECONDS: Final[float] = 0.5
INSTALL_LINE_MAX_CHARS: Final[int] = 4096


class StepResultDAO(BaseModel):
    """The step's ending, independent of the leader's exit status."""

    model_config = ConfigDict(frozen=True)

    ending: Literal["exited", "timed_out", "cancelled", "spawn_failed"]
    returncode: int | None
    spawn_errno: int | None = None


class StepRunner(Protocol):
    """Run one install step and join its group before returning."""

    async def run(
        self,
        *,
        argv: list[str],
        environment: Mapping[str, str],
        on_line: Callable[[str], Awaitable[None]],
        cancelled: asyncio.Event,
        timeout_seconds: float,
    ) -> StepResultDAO: ...


class SubprocessStepRunner:
    """Run steps under the installer owner's process lifetime."""

    def __init__(self, *, cwd: Path) -> None:
        self._cwd = cwd
        self._current_group: OwnedProcessGroup | None = None

    def kill_current_group_now(self) -> None:
        """Kill the active group from the watchdog thread, if a step owns one."""
        group = self._current_group
        if group is not None:
            group.kill_group_now()

    async def run(
        self,
        *,
        argv: list[str],
        environment: Mapping[str, str],
        on_line: Callable[[str], Awaitable[None]],
        cancelled: asyncio.Event,
        timeout_seconds: float,
    ) -> StepResultDAO:
        """Run one command and settle its process group and output before returning."""
        if cancelled.is_set():
            return StepResultDAO(ending="cancelled", returncode=None)
        try:
            group = await OwnedProcessGroup.spawn(
                argv=argv,
                cwd=self._cwd,
                environment={**os.environ, **environment},
                with_stdin=False,
                merge_stderr=True,
            )
        except OSError as error:
            return StepResultDAO(ending="spawn_failed", returncode=None, spawn_errno=error.errno)
        self._current_group = group
        try:
            return await self._wait_for_step(
                group=group,
                on_line=on_line,
                cancelled=cancelled,
                timeout_seconds=timeout_seconds,
            )
        finally:
            self._current_group = None

    async def _wait_for_step(
        self,
        *,
        group: OwnedProcessGroup,
        on_line: Callable[[str], Awaitable[None]],
        cancelled: asyncio.Event,
        timeout_seconds: float,
    ) -> StepResultDAO:
        reader = group.leader_output
        output = asyncio.create_task(_stream_step_lines(reader=reader, on_line=on_line))
        leader = asyncio.create_task(group.wait_leader())
        stopping = asyncio.create_task(cancelled.wait())
        try:
            done, _ = await asyncio.wait(
                (leader, stopping),
                timeout=timeout_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            await group.terminate(grace_seconds=OWNED_GROUP_TERM_GRACE_SECONDS)
            try:
                with suppress(TimeoutError):
                    await asyncio.wait_for(output, timeout=STEP_OUTPUT_DRAIN_SECONDS)
            finally:
                # StreamReader has no public close; on Python 3.11 the pipe transport
                # may still be open if a descendant escaped the owned group.
                transport: asyncio.BaseTransport | None = reader._transport  # type: ignore[attr-defined]
                if transport is not None:
                    transport.close()
                for task in (leader, stopping, output):
                    task.cancel()
                await asyncio.gather(leader, stopping, output, return_exceptions=True)
        returncode = await group.wait_leader()
        if cancelled.is_set():
            return StepResultDAO(ending="cancelled", returncode=returncode)
        if not done:
            return StepResultDAO(ending="timed_out", returncode=returncode)
        return StepResultDAO(ending="exited", returncode=returncode)


def bounded_install_line(*, line: str) -> str:
    """Return at most 4,096 characters including the truncation marker."""
    return line if len(line) <= INSTALL_LINE_MAX_CHARS else line[: INSTALL_LINE_MAX_CHARS - 1] + "…"


async def _stream_step_lines(
    *, reader: asyncio.StreamReader, on_line: Callable[[str], Awaitable[None]]
) -> None:
    """Decode merged output in order without buffering arbitrarily long lines."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pending = ""
    while True:
        chunk = await reader.read(8192)
        text = decoder.decode(chunk, final=not chunk)
        *complete, last = text.split("\n")
        for piece in complete:
            await on_line(bounded_install_line(line=(pending + piece).removesuffix("\r")))
            pending = ""
        # Keep an extra char to distinguish truncation from CRLF, and one for a trailing CR.
        pending = (pending + last)[: INSTALL_LINE_MAX_CHARS + 2]
        if not chunk:
            if pending:
                await on_line(bounded_install_line(line=pending.removesuffix("\r")))
            return
