"""Worktree journeys through the real helper, Git and SQLite registry."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path
from typing import Literal
from uuid import uuid4

from tests.desktop.conftest import desktop_helper_process, register_session_metadata
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore


def git(*, cwd: Path, args: list[str]) -> str:
    """Run Git independently of the helper and return its output."""
    return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()


async def test_named_worktree_is_created_in_the_background(tmp_path: Path) -> None:
    """Create at the original HEAD without changing the dirty source, and replay after restart."""
    project = tmp_path / "atlas"
    project.mkdir()
    git(cwd=project, args=["init", "-q"])
    git(cwd=project, args=["config", "user.name", "Test"])
    git(cwd=project, args=["config", "user.email", "test@example.com"])
    source = project / "notes.txt"
    source.write_text("original\n", encoding="utf-8")
    git(cwd=project, args=["add", "notes.txt"])
    git(cwd=project, args=["commit", "-qm", "initial"])
    head = git(cwd=project, args=["rev-parse", "HEAD"])
    source.write_text("staged\n", encoding="utf-8")
    git(cwd=project, args=["add", "notes.txt"])
    source.write_text("dirty\n", encoding="utf-8")
    status = git(cwd=project, args=["status", "--porcelain=v1"])
    index = git(cwd=project, args=["diff", "--cached"])
    desktop = tmp_path / "desktop"
    payload = {"request_id": str(uuid4()), "kind": "worktree", "project_home": str(project), "name": "chart-legend"}
    argv = (sys.executable, "-m", "tests.desktop.project_folder_helper", "--desktop-home", str(desktop))
    async with desktop_helper_process(argv=argv, stderr_path=tmp_path / "helper.stderr") as helper:
        reply = await helper.request(operation="project_folder_create", payload=payload)
        assert reply["outcome"] == "ok", reply
        assert reply["payload"]["state"] == "creating"
        async with asyncio.timeout(10):
            while True:
                response = await helper.request(operation="project_folder_get", payload={"folder_id": payload["request_id"]})
                folder = response["payload"]["folder"]
                if folder["state"] != "creating":
                    break
                await asyncio.sleep(0.02)
        assert folder["state"] == "ready", folder
        target = desktop.resolve() / "worktrees" / "atlas" / "chart-legend"
        assert folder["folder_path"] == str(target)
        assert folder["branch"] == "slo/chart-legend"
        assert folder["base_commit"] == head
        assert git(cwd=target, args=["rev-parse", "HEAD"]) == head
        assert git(cwd=target, args=["symbolic-ref", "--short", "HEAD"]) == "slo/chart-legend"
        assert git(cwd=project, args=["branch", "--list", "slo/chart-legend"]).strip() == "+ slo/chart-legend"
        assert (await helper.request(operation="project_folder_create", payload=payload))["payload"] == folder
        helper.close_stdin()
        assert await helper.wait() == 0
    async with desktop_helper_process(argv=argv, stderr_path=tmp_path / "restart.stderr") as helper:
        assert (await helper.request(operation="project_folder_list"))["payload"]["folders"] == [folder]
        assert (await helper.request(operation="project_folder_create", payload=payload))["payload"] == folder
        helper.close_stdin()
        assert await helper.wait() == 0
    assert git(cwd=project, args=["rev-parse", "HEAD"]) == head
    assert git(cwd=project, args=["status", "--porcelain=v1"]) == status
    assert git(cwd=project, args=["diff", "--cached"]) == index
    assert source.read_text(encoding="utf-8") == "dirty\n"


async def test_slow_git_does_not_block_other_requests(tmp_path: Path, session_history_store: FilesystemSessionHistoryStore) -> None:
    """Session requests and folder progress answer while real Git is gated."""
    import shutil
    from tests.desktop.gated_git import write_gated_git

    project = tmp_path / "atlas"
    project.mkdir()
    git(cwd=project, args=["init", "-q"])
    git(cwd=project, args=["config", "user.name", "Test"])
    git(cwd=project, args=["config", "user.email", "test@example.com"])
    (project / "file").write_text("content", encoding="utf-8")
    git(cwd=project, args=["add", "file"])
    git(cwd=project, args=["commit", "-qm", "initial"])
    real_git = shutil.which("git")
    assert real_git is not None
    gated = write_gated_git(directory=tmp_path, real_git=Path(real_git), mode="hold_before_add")
    folder_id = str(uuid4())
    session_id = str(uuid4())
    await register_session_metadata(history_store=session_history_store, session_id=session_id, workdir=project)
    argv = (sys.executable, "-m", "tests.desktop.project_folder_helper", "--desktop-home", str(tmp_path / "desktop"), "--git", str(gated.path))
    async with desktop_helper_process(argv=argv, stderr_path=tmp_path / "helper.stderr") as helper:
        created = await helper.request(operation="project_folder_create", payload={"request_id": folder_id, "kind": "worktree", "project_home": str(project), "name": "slow"})
        assert created["payload"]["state"] == "creating"
        async with asyncio.timeout(10):
            while not gated.pid_log.exists() or "holding" not in gated.pid_log.read_text():
                await asyncio.sleep(0.02)
            listing = await helper.request(operation="list_sessions")
            history = await helper.request(operation="read_session_history", payload={"session_id": session_id, "after_sequence": 0})
            progress = await helper.request(operation="project_folder_get", payload={"folder_id": folder_id})
            assert listing["outcome"] == "ok"
            assert history["outcome"] == "ok", history
            assert progress["payload"]["folder"]["state"] == "creating"
            assert not gated.gate_file.exists()
            gated.open_gate()
            while True:
                progress = await helper.request(operation="project_folder_get", payload={"folder_id": folder_id})
                if progress["payload"]["folder"]["state"] != "creating":
                    break
                await asyncio.sleep(0.02)
            assert progress["payload"]["folder"]["state"] == "ready", progress
        helper.close_stdin()
        assert await helper.wait() == 0


async def test_git_deadline_reaps_child_and_classifies_effect(tmp_path: Path) -> None:
    """A deadline before and after Git effects reaps the group and preserves evidence."""
    import os
    import shutil
    from tests.desktop.gated_git import write_gated_git

    project = tmp_path / "atlas"
    project.mkdir()
    git(cwd=project, args=["init", "-q"])
    git(cwd=project, args=["config", "user.name", "Test"])
    git(cwd=project, args=["config", "user.email", "test@example.com"])
    (project / "file").write_text("content", encoding="utf-8")
    git(cwd=project, args=["add", "file"])
    git(cwd=project, args=["commit", "-qm", "initial"])
    real_git = shutil.which("git")
    assert real_git is not None
    # Give Git setup time on loaded CI, but expire well before the wrapper's ~30 s hold ends.
    worktree_deadline_seconds: int = 10
    state_poll_guard_seconds: int = worktree_deadline_seconds + 35
    cases: tuple[tuple[Literal["hold_before_add", "hang_after_add"], str, str], ...] = (
        ("hold_before_add", "holding", "failed"),
        ("hang_after_add", "created", "needs_attention"),
    )
    for mode, marker, expected in cases:
        directory: Path = tmp_path / mode
        directory.mkdir()
        gated = write_gated_git(directory=directory, real_git=Path(real_git), mode=mode)
        folder_id: str = str(uuid4())
        name: str = mode.replace("_", "-")
        argv: tuple[str, ...] = (
            sys.executable,
            "-m",
            "tests.desktop.project_folder_helper",
            "--desktop-home",
            str(directory / "desktop"),
            "--git",
            str(gated.path),
            "--worktree-deadline",
            str(worktree_deadline_seconds),
        )
        async with desktop_helper_process(argv=argv, stderr_path=directory / "helper.stderr") as helper:
            try:
                created = await helper.request(
                    operation="project_folder_create",
                    payload={
                        "request_id": folder_id,
                        "kind": "worktree",
                        "project_home": str(project),
                        "name": name,
                    },
                )
                assert created["payload"]["state"] == "creating"
                async with asyncio.timeout(delay=state_poll_guard_seconds):
                    while True:
                        result = await helper.request(
                            operation="project_folder_get", payload={"folder_id": folder_id}
                        )
                        folder = result["payload"]["folder"]
                        if folder["state"] != "creating":
                            break
                        await asyncio.sleep(delay=0.05)
                assert folder["state"] == expected, folder
                assert folder["problem"] == "deadline_exceeded"
                assert Path(folder["folder_path"]).is_dir() == (marker == "created")
                assert gated.recorded_pids()
                assert gated.recorded_descendants()
                git_events: list[str] = gated.pid_log.read_text(encoding="utf-8").splitlines()
                assert marker in git_events and "descendant_signal:15" in git_events, git_events
                assert git_events.index(marker) < git_events.index("descendant_signal:15"), git_events
                for pid in gated.recorded_pids() + gated.recorded_descendants():
                    try:
                        os.kill(pid, 0)  # Positional-only standard library API.
                    except ProcessLookupError:
                        continue
                    raise AssertionError(f"Git process {pid} survived deadline")
            finally:
                helper.close_stdin()
                exit_code: int = await helper.wait()
            assert exit_code == 0


async def test_restart_inspects_git_effects_after_helper_disconnect(tmp_path: Path) -> None:
    """Disconnect reaps Git; recovery preserves and inspects effects, including unknown state."""
    import os
    import shutil
    from tests.desktop.gated_git import write_gated_git

    project = tmp_path / "atlas"
    project.mkdir()
    git(cwd=project, args=["init", "-q"])
    git(cwd=project, args=["config", "user.name", "Test"])
    git(cwd=project, args=["config", "user.email", "test@example.com"])
    (project / "file").write_text("content", encoding="utf-8")
    git(cwd=project, args=["add", "file"])
    git(cwd=project, args=["commit", "-qm", "initial"])
    real_git = shutil.which("git")
    assert real_git is not None
    for mode, expected in [("before", "failed"), ("after", "needs_attention"), ("unknown", "needs_attention")]:
        directory = tmp_path / mode
        directory.mkdir()
        gated = write_gated_git(directory=directory, real_git=Path(real_git), mode="hang_after_add" if mode == "after" else "hold_before_add")
        desktop = directory / "desktop"
        folder_id = str(uuid4())
        name = "restart-" + mode
        argv = (sys.executable, "-m", "tests.desktop.project_folder_helper", "--desktop-home", str(desktop), "--git", str(gated.path))
        async with desktop_helper_process(argv=argv, stderr_path=directory / "helper.stderr") as helper:
            result = await helper.request(operation="project_folder_create", payload={"request_id": folder_id, "kind": "worktree", "project_home": str(project), "name": name})
            assert result["payload"]["state"] == "creating"
            marker = "created" if mode == "after" else "holding"
            async with asyncio.timeout(10):
                while not gated.pid_log.exists() or marker not in gated.pid_log.read_text():
                    await asyncio.sleep(0.02)
            helper.close_stdin()
            assert await helper.wait() == 0
        assert gated.recorded_descendants()
        assert "descendant_signal:15" in gated.pid_log.read_text()
        for pid in gated.recorded_pids() + gated.recorded_descendants():
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            raise AssertionError(f"Git process {pid} survived disconnect")
        target = desktop / "worktrees" / "atlas" / name
        if mode == "after":
            assert target.is_dir()
            shutil.rmtree(target)  # Simulate an independently removed target, leaving Git metadata intact.
            assert git(cwd=project, args=["branch", "--list", "slo/" + name])
            assert str(target) in git(cwd=project, args=["worktree", "list", "--porcelain"])
        restart_git = directory / "missing-git" if mode == "unknown" else gated.path
        restart = (sys.executable, "-m", "tests.desktop.project_folder_helper", "--desktop-home", str(desktop), "--git", str(restart_git))
        async with desktop_helper_process(argv=restart, stderr_path=directory / "restart.stderr") as helper:
            async with asyncio.timeout(10):
                while True:
                    result = await helper.request(operation="project_folder_get", payload={"folder_id": folder_id})
                    folder = result["payload"]["folder"]
                    if folder["state"] != "creating":
                        break
                    await asyncio.sleep(0.02)
            assert folder["state"] == expected, folder
            assert folder["problem"] == "helper_restarted"
            helper.close_stdin()
            assert await helper.wait() == 0
        if mode == "after":
            assert git(cwd=project, args=["branch", "--list", "slo/" + name])
            assert str(target) in git(cwd=project, args=["worktree", "list", "--porcelain"])


def make_checkout(*, project: Path, commit: bool = True) -> None:
    """Create a disposable primary Git checkout, optionally without a commit."""
    project.mkdir(parents=True)
    git(cwd=project, args=["init", "-q"])
    git(cwd=project, args=["config", "user.name", "Test"])
    git(cwd=project, args=["config", "user.email", "test@example.com"])
    if commit:
        (project / "file").write_text("original", encoding="utf-8")
        git(cwd=project, args=["add", "file"])
        git(cwd=project, args=["commit", "-qm", "initial"])


async def test_worktree_guards_prevent_unintended_changes(tmp_path: Path) -> None:
    """Refuse unsafe homes and branch collisions without creating Git effects."""
    project = tmp_path / "atlas"
    make_checkout(project=project)
    plain = tmp_path / "plain"
    plain.mkdir()
    unborn = tmp_path / "unborn"
    make_checkout(project=unborn, commit=False)
    linked = tmp_path / "linked"
    git(cwd=project, args=["worktree", "add", "-qb", "linked", str(linked)])
    git(cwd=project, args=["branch", "slo/existing"])
    desktop = tmp_path / "desktop"
    argv = (sys.executable, "-m", "tests.desktop.project_folder_helper", "--desktop-home", str(desktop))
    async with desktop_helper_process(argv=argv, stderr_path=tmp_path / "guards.stderr") as helper:
        for home, name, expected in [(plain, "plain", "not_a_git_checkout"), (linked, "linked", "linked_checkout"), (unborn, "unborn", "unborn_head"), (project, "existing", "branch_exists")]:
            folder_id = str(uuid4())
            result = await helper.request(operation="project_folder_create", payload={"request_id": folder_id, "kind": "worktree", "project_home": str(home), "name": name})
            assert result["payload"]["state"] == "creating", result
            async with asyncio.timeout(10):
                while True:
                    folder = (await helper.request(operation="project_folder_get", payload={"folder_id": folder_id}))["payload"]["folder"]
                    if folder["state"] != "creating":
                        break
                    await asyncio.sleep(0.02)
            assert (folder["state"], folder["problem"]) == ("failed", expected)
            assert not Path(folder["folder_path"]).exists()
        bad = await helper.request(operation="project_folder_create", payload={"request_id": str(uuid4()), "kind": "worktree", "project_home": str(project), "name": "Bad--name"})
        assert bad["outcome"] == "error" and bad["error"]["code"] == "invalid_request", bad
        helper.close_stdin()
        assert await helper.wait() == 0
    assert git(cwd=project, args=["branch", "--list", "slo/existing"]) == "slo/existing"
    assert (project / "file").read_text(encoding="utf-8") == "original"


async def test_start_check_allows_new_commits(tmp_path: Path) -> None:
    """A ready worktree remains startable after commits, but not after removal."""
    import shutil

    project = tmp_path / "atlas"
    make_checkout(project=project)
    desktop = tmp_path / "desktop"
    folder_id = str(uuid4())
    argv = (sys.executable, "-m", "tests.desktop.project_folder_helper", "--desktop-home", str(desktop))
    async with desktop_helper_process(argv=argv, stderr_path=tmp_path / "start.stderr") as helper:
        created = await helper.request(operation="project_folder_create", payload={"request_id": folder_id, "kind": "worktree", "project_home": str(project), "name": "chart-legend"})
        assert created["payload"]["state"] == "creating"
        async with asyncio.timeout(10):
            while True:
                folder = (await helper.request(operation="project_folder_get", payload={"folder_id": folder_id}))["payload"]["folder"]
                if folder["state"] != "creating":
                    break
                await asyncio.sleep(0.02)
        assert folder["state"] == "ready", folder
        target = Path(folder["folder_path"])
        (target / "file").write_text("new commit", encoding="utf-8")
        git(cwd=target, args=["add", "file"])
        git(cwd=target, args=["commit", "-qm", "new commit"])
        assert git(cwd=target, args=["rev-parse", "HEAD"]) != folder["base_commit"]
        start = await helper.request(operation="project_folder_get_startable", payload={"folder_id": folder_id})
        assert start["outcome"] == "ok", start
        assert start["payload"]["folder_id"] == folder_id
        shutil.rmtree(target)
        refused = await helper.request(operation="project_folder_get_startable", payload={"folder_id": folder_id})
        assert refused["outcome"] == "error" and refused["error"]["code"] == "project_folder_unavailable", refused
        helper.close_stdin()
        assert await helper.wait() == 0


async def test_worktree_destination_guards_preserve_effects(tmp_path: Path) -> None:
    """Occupied paths, unsafe managed parents and basename collisions never alter Git."""
    project = tmp_path / "one" / "atlas"
    other = tmp_path / "two" / "atlas"
    make_checkout(project=project)
    make_checkout(project=other)
    desktop = tmp_path / "desktop"
    occupied = desktop / "worktrees" / "atlas" / "occupied"
    occupied.mkdir(parents=True)
    (occupied / "keep").write_text("untouched", encoding="utf-8")
    argv = (sys.executable, "-m", "tests.desktop.project_folder_helper", "--desktop-home", str(desktop))
    async with desktop_helper_process(argv=argv, stderr_path=tmp_path / "dest.stderr") as helper:
        refusal = await helper.request(operation="project_folder_create", payload={"request_id": str(uuid4()), "kind": "worktree", "project_home": str(project), "name": "occupied"})
        assert refusal["error"]["code"] == "project_folder_conflict", refusal
        folder_id = str(uuid4())
        created = await helper.request(operation="project_folder_create", payload={"request_id": folder_id, "kind": "worktree", "project_home": str(project), "name": "shared"})
        assert created["payload"]["state"] == "creating"
        async with asyncio.timeout(10):
            while True:
                folder = (await helper.request(operation="project_folder_get", payload={"folder_id": folder_id}))["payload"]["folder"]
                if folder["state"] != "creating":
                    break
                await asyncio.sleep(0.02)
        assert folder["state"] == "ready", folder
        collision = await helper.request(operation="project_folder_create", payload={"request_id": str(uuid4()), "kind": "worktree", "project_home": str(other), "name": "shared"})
        assert collision["error"]["code"] == "project_folder_conflict", collision
        helper.close_stdin()
        assert await helper.wait() == 0
    assert (occupied / "keep").read_text(encoding="utf-8") == "untouched"
    assert not git(cwd=project, args=["branch", "--list", "slo/occupied"])
    assert not git(cwd=other, args=["branch", "--list", "slo/shared"])
    assert git(cwd=project, args=["worktree", "list", "--porcelain"]).count("worktree ") == 2
    assert git(cwd=other, args=["worktree", "list", "--porcelain"]).count("worktree ") == 1
    unsafe_desktop = tmp_path / "unsafe"
    unsafe_desktop.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (unsafe_desktop / "worktrees").symlink_to(outside, target_is_directory=True)
    argv = (sys.executable, "-m", "tests.desktop.project_folder_helper", "--desktop-home", str(unsafe_desktop))
    async with desktop_helper_process(argv=argv, stderr_path=tmp_path / "unsafe.stderr") as helper:
        folder_id = str(uuid4())
        created = await helper.request(operation="project_folder_create", payload={"request_id": folder_id, "kind": "worktree", "project_home": str(project), "name": "unsafe"})
        assert created["payload"]["state"] == "creating", created
        async with asyncio.timeout(10):
            while True:
                folder = (await helper.request(operation="project_folder_get", payload={"folder_id": folder_id}))["payload"]["folder"]
                if folder["state"] != "creating":
                    break
                await asyncio.sleep(0.02)
        assert (folder["state"], folder["problem"]) == ("failed", "desktop_home_unavailable")
        helper.close_stdin()
        assert await helper.wait() == 0
    assert list(outside.iterdir()) == []
    assert not git(cwd=project, args=["branch", "--list", "slo/unsafe"])


async def test_worktree_destination_occupied_after_reservation(tmp_path: Path) -> None:
    """A destination appearing in the lane is refused without touching it or Git."""
    import shutil
    from tests.desktop.gated_git import write_gated_git

    project = tmp_path / "atlas"
    make_checkout(project=project)
    real_git = shutil.which("git")
    assert real_git is not None
    gated = write_gated_git(directory=tmp_path, real_git=Path(real_git), mode="hold_before_guard")
    desktop = tmp_path / "desktop"
    target = desktop / "worktrees" / "atlas" / "late"
    folder_id = str(uuid4())
    argv = (sys.executable, "-m", "tests.desktop.project_folder_helper", "--desktop-home", str(desktop), "--git", str(gated.path))
    async with desktop_helper_process(argv=argv, stderr_path=tmp_path / "late.stderr") as helper:
        result = await helper.request(operation="project_folder_create", payload={"request_id": folder_id, "kind": "worktree", "project_home": str(project), "name": "late"})
        assert result["payload"]["state"] == "creating"
        async with asyncio.timeout(10):
            while not gated.pid_log.exists() or "guard_holding" not in gated.pid_log.read_text():
                await asyncio.sleep(0.02)
            target.mkdir(parents=True)
            (target / "keep").write_text("untouched", encoding="utf-8")
            gated.open_gate()
            while True:
                folder = (await helper.request(operation="project_folder_get", payload={"folder_id": folder_id}))["payload"]["folder"]
                if folder["state"] != "creating":
                    break
                await asyncio.sleep(0.02)
        assert (folder["state"], folder["problem"]) == ("failed", "destination_occupied")
        helper.close_stdin()
        assert await helper.wait() == 0
    assert (target / "keep").read_text(encoding="utf-8") == "untouched"
    assert not git(cwd=project, args=["branch", "--list", "slo/late"])
    assert str(target) not in git(cwd=project, args=["worktree", "list", "--porcelain"])
