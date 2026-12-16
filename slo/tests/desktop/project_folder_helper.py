"""Launch the real desktop helper with a disposable project folder service."""

from __future__ import annotations

import argparse
import asyncio
import time
from pathlib import Path

from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.ownership import SessionOwnershipLeaseStore
from src.channels.gateway import ChannelGateway
from src.cli.desktop_commands import run_default_helper
from src.desktop.history.reader import SessionHistoryReader
from src.desktop.project_folders.git import ProjectWorktreeGit
from src.desktop.project_folders.provisioner import WorkspaceDirectoryTarget, make_workspace_directory
from src.desktop.project_folders.service import ProjectFolderService
from src.desktop.sessions.deleter import SessionDeleter
from src.desktop.sessions.finder import LiveSessionFinder


class GatedWorkspaceDirectoryMaker:
    """Hold the real directory effect until a bounded test gate opens."""

    def __init__(self, *, gate_file: Path) -> None:
        """Bind the gate path."""
        self._gate_file = gate_file

    def __call__(self, target: WorkspaceDirectoryTarget) -> None:
        """Wait at most five seconds and then perform the actual effect."""
        deadline = time.monotonic() + 5
        while not self._gate_file.exists():
            if time.monotonic() >= deadline:
                raise TimeoutError("gate did not open")
            time.sleep(0.02)
        make_workspace_directory(target)


async def main() -> int:
    """Build the injected service in the helper's event loop."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--desktop-home", type=Path, required=True)
    parser.add_argument("--gate-file", type=Path)
    parser.add_argument("--git", type=Path)
    parser.add_argument("--lane-capacity", type=int, default=8)
    parser.add_argument("--workspace-deadline", type=float, default=10.0)
    parser.add_argument("--worktree-deadline", type=float, default=180.0)
    args = parser.parse_args()
    maker = (
        GatedWorkspaceDirectoryMaker(gate_file=args.gate_file) if args.gate_file else make_workspace_directory
    )
    history_store = FilesystemSessionHistoryStore()
    gateway = await ChannelGateway.default()
    history_reader = SessionHistoryReader(history_store=history_store)
    finder = LiveSessionFinder(
        lease_store=SessionOwnershipLeaseStore(history_root=history_store.root),
        gateway=gateway,
        history_store=history_store,
        history_reader=history_reader,
    )
    try:
        deleter = SessionDeleter(finder=finder.with_sidebar_lineage(), history_store=history_store)
        service = ProjectFolderService.create(
            desktop_home=args.desktop_home,
            make_workspace_directory=maker,
            lane_capacity=args.lane_capacity,
            workspace_deadline_seconds=args.workspace_deadline,
            worktree_git=ProjectWorktreeGit(git_executable=args.git),
            worktree_deadline_seconds=args.worktree_deadline,
            session_deleter=deleter,
        )
        return await run_default_helper(project_folders=service, session_deleter=deleter)
    finally:
        await gateway.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
