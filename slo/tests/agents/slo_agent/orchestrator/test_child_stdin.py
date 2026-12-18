"""Workflows, resumed workflows and sub-agents never hold the user's keyboard (spec 119.a.2)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

from src.agents.slo_agent.orchestrator.launch_tool import LaunchWorkflowTool
from src.agents.slo_agent.orchestrator.process import SubAgentProcess
from src.agents.slo_agent.orchestrator.dao import SubAgentTaskDAO
from src.agents.slo_agent.orchestrator.registry import ProcessRegistry
from src.agents.slo_agent.orchestrator.relaunch import WorkflowRelauncher
from src.agents.slo_agent.orchestrator.workflow_registry import WorkflowHandleDAO, WorkflowHandleStore
from src.agents.slo_agent.events.stream import AgentStreamEventDAO
from tests.agents.conftest import UserTerminal

_KEYS: str = "abcdefghijklmnopqrstuvwxyz"
_DISPATCH_ID: str = "44444444-4444-4444-8444-444444444444"
_READ_STDIN: str = (
    "import os, select\n"
    "if select.select([0], [], [], 2)[0]:\n"
    "    os.read(0, 1024)\n"
)


class _StdinReadingSpawn:
    """Starts a real child that reads stdin, keeping every production spawn option."""

    def __init__(self) -> None:
        """Start with no children launched."""
        self.launches: int = 0

    async def __call__(self, *argv: str, **options: Any) -> asyncio.subprocess.Process:
        """Replace only the program; the launcher's own options decide its stdin."""
        self.launches += 1
        child = await asyncio.create_subprocess_exec(sys.executable, "-I", "-c", _READ_STDIN, **options)
        await child.wait()
        return child


def _handle(*, cwd: Path) -> WorkflowHandleDAO:
    """Build a stalled workflow that can be resumed."""
    return WorkflowHandleDAO(
        workflow_id="wf-1",
        owner_session_id="owner-1",
        orchestrator_session_id="orchestrator-1",
        pid=1234,
        brief="resume the original workflow",
        cwd=str(cwd),
        state="stalled",
    )


async def _channels_reachable() -> bool:
    """Report the channel queue as reachable."""
    return True


async def _launch(*, root: Path, spawn: _StdinReadingSpawn) -> None:
    """Launch a workflow through the tool the agent calls."""
    launch = LaunchWorkflowTool.build(
        owner_session_id="owner-1",
        default_model=None,
        handle_store=WorkflowHandleStore(history_root=root, pid_alive=lambda pid: True),
        spawn=spawn,
        history_root=root,
        channels_reachable=_channels_reachable,
    )
    await launch.ainvoke({"brief": "bounded", "cwd": str(root)})


async def _resume(*, root: Path, spawn: _StdinReadingSpawn) -> None:
    """Resume a workflow."""
    await WorkflowRelauncher.invoke(handle=_handle(cwd=root), history_root=root, spawn=spawn)


async def _resume_for_adoption(*, root: Path, spawn: _StdinReadingSpawn) -> None:
    """Resume a workflow through the command that adopts the new process."""
    async with WorkflowRelauncher.spawn_for_adoption(
        handle=_handle(cwd=root), history_root=root, spawn=spawn
    ):
        pass


async def _run_sub_agent(*, root: Path, spawn: _StdinReadingSpawn) -> None:
    """Run one sub-agent process."""
    registry = ProcessRegistry()
    task = SubAgentTaskDAO(task_summary="Read stdin", task_id="task-1", prompt="bounded")
    registry.begin_dispatch(dispatch_id=_DISPATCH_ID)
    execution_id: str = registry.register(
        dispatch_id=_DISPATCH_ID, task_id="task-1", session_id="child-1", task=task
    )

    async def relay(event: AgentStreamEventDAO) -> None:
        """Discard relayed events."""

    await SubAgentProcess(
        task=task,
        session_id="child-1",
        model=None,
        relay=relay,
        registry=registry,
        execution_id=execution_id,
        spawn=spawn,
    ).run()


@pytest.mark.parametrize("start", [_launch, _resume, _resume_for_adoption, _run_sub_agent])
async def test_background_process_leaves_typed_keys_for_slo(
    user_terminal: UserTerminal, tmp_path: Path, start: Any
) -> None:
    """A child that reads stdin gets nothing; every typed key is still waiting for Slo."""
    spawn = _StdinReadingSpawn()
    user_terminal.type_keys(keys=_KEYS)

    await start(root=tmp_path, spawn=spawn)

    assert spawn.launches == 1
    assert user_terminal.unread_keys() == _KEYS
