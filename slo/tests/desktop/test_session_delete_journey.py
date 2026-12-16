"""Session deletion journeys through the real helper wire protocol (sidebar-delete).

A real ``slo desktop-helper`` process answers ``session_delete`` over pipes. Sessions live in a
real per-test ``SLO_HOME`` history root; liveness comes from the real lease store and channel
gateway, exactly as ``list_sessions`` reads them. No collaborator is mocked.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import uuid4

from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.sessions.ownership import SessionOwnershipLeaseStore
from src.channels.gateway import ChannelGateway
from tests.desktop.conftest import (
    desktop_helper_process,
    open_agent_participant,
    open_live_signals,
    register_session_metadata,
)
from tests.desktop.conftest import HELPER_ARGV


async def request_delete(helper, *, session_id: str) -> dict:
    """Send one session_delete request and return its response frame."""
    return await helper.request(operation="session_delete", payload={"session_id": session_id})


async def test_stopped_session_with_sub_agent_child_is_deleted_with_its_descendants(
    tmp_path: Path,
    session_history_store: FilesystemSessionHistoryStore,
    desktop_helper,
) -> None:
    """A stopped parent and its stopped sub-agent disappear; an unrelated session stays."""
    parent_id: str = str(uuid4())
    child_id: str = str(uuid4())
    unrelated_id: str = str(uuid4())
    await register_session_metadata(
        history_store=session_history_store, session_id=parent_id, workdir=tmp_path
    )
    await session_history_store.ensure_session(
        session_id=child_id,
        workdir=tmp_path,
        model_name="model-x",
        parent_session_id=parent_id,
        session_role="sub_agent",
    )
    await register_session_metadata(
        history_store=session_history_store, session_id=unrelated_id, workdir=tmp_path
    )

    response = await request_delete(desktop_helper, session_id=parent_id)

    assert response["outcome"] == "ok", response
    assert sorted(response["payload"]["deleted_session_ids"]) == sorted([parent_id, child_id])
    assert not (session_history_store.root / parent_id).exists()
    assert not (session_history_store.root / child_id).exists()
    assert (session_history_store.root / unrelated_id / "session.json").is_file()
    desktop_helper.close_stdin()
    assert await desktop_helper.wait() == 0


async def test_legacy_children_directory_child_is_deleted_with_its_orchestrator(
    tmp_path: Path,
    session_history_store: FilesystemSessionHistoryStore,
    desktop_helper,
) -> None:
    """A child linked only by the legacy ``children/`` directory is deleted with its parent."""
    parent_id: str = str(uuid4())
    child_id: str = str(uuid4())
    await register_session_metadata(
        history_store=session_history_store, session_id=parent_id, workdir=tmp_path
    )
    await register_session_metadata(
        history_store=session_history_store, session_id=child_id, workdir=tmp_path
    )
    (session_history_store.root / parent_id / "children" / child_id).mkdir(parents=True)

    response = await request_delete(desktop_helper, session_id=parent_id)

    assert response["outcome"] == "ok", response
    assert sorted(response["payload"]["deleted_session_ids"]) == sorted([parent_id, child_id])
    assert not (session_history_store.root / child_id).exists()
    desktop_helper.close_stdin()
    assert await desktop_helper.wait() == 0


async def test_delete_refuses_a_live_session(
    tmp_path: Path,
    session_history_store: FilesystemSessionHistoryStore,
    lease_store: SessionOwnershipLeaseStore,
    channel_gateway: ChannelGateway,
    desktop_helper,
) -> None:
    """A session with a live lease and fresh participant cannot be deleted."""
    session_id: str = str(uuid4())
    await register_session_metadata(
        history_store=session_history_store, session_id=session_id, workdir=tmp_path
    )
    await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=session_id)

    response = await request_delete(desktop_helper, session_id=session_id)

    assert response["outcome"] == "error"
    assert response["error"]["code"] == "session_is_running", response
    assert (session_history_store.root / session_id / "session.json").is_file()
    desktop_helper.close_stdin()
    assert await desktop_helper.wait() == 0


async def test_delete_refuses_when_only_a_descendant_is_running(
    tmp_path: Path,
    session_history_store: FilesystemSessionHistoryStore,
    channel_gateway: ChannelGateway,
    desktop_helper,
) -> None:
    """A stopped parent keeps its history while a headless descendant is running."""
    parent_id: str = str(uuid4())
    child_id: str = str(uuid4())
    await register_session_metadata(
        history_store=session_history_store, session_id=parent_id, workdir=tmp_path
    )
    await session_history_store.ensure_session(
        session_id=child_id,
        workdir=tmp_path,
        model_name="model-x",
        parent_session_id=parent_id,
        session_role="sub_agent",
    )
    await open_agent_participant(gateway=channel_gateway, session_id=child_id)

    response = await request_delete(desktop_helper, session_id=parent_id)

    assert response["outcome"] == "error"
    assert response["error"]["code"] == "session_is_running", response
    assert (session_history_store.root / parent_id / "session.json").is_file()
    assert (session_history_store.root / child_id / "session.json").is_file()
    desktop_helper.close_stdin()
    assert await desktop_helper.wait() == 0


async def test_delete_refuses_a_headless_session(
    tmp_path: Path,
    session_history_store: FilesystemSessionHistoryStore,
    channel_gateway: ChannelGateway,
    desktop_helper,
) -> None:
    """A headless session (fresh participant, no lease) is running for deletion purposes."""
    session_id: str = str(uuid4())
    await register_session_metadata(
        history_store=session_history_store, session_id=session_id, workdir=tmp_path
    )
    await open_agent_participant(gateway=channel_gateway, session_id=session_id)

    response = await request_delete(desktop_helper, session_id=session_id)

    assert response["outcome"] == "error"
    assert response["error"]["code"] == "session_is_running", response
    desktop_helper.close_stdin()
    assert await desktop_helper.wait() == 0


async def test_delete_of_an_unknown_session_is_session_not_found(
    tmp_path: Path,
    desktop_helper,
) -> None:
    """An unknown canonical id is refused without touching the history root."""
    unknown_id: str = str(uuid4())

    response = await request_delete(desktop_helper, session_id=unknown_id)

    assert response["outcome"] == "error"
    assert response["error"]["code"] == "session_not_found", response
    desktop_helper.close_stdin()
    assert await desktop_helper.wait() == 0


async def test_delete_refuses_a_non_canonical_session_id(
    tmp_path: Path,
    desktop_helper,
) -> None:
    """An id the desktop cannot address is refused as invalid, and nothing is deleted."""
    response = await request_delete(desktop_helper, session_id="not-a-uuid")

    assert response["outcome"] == "error"
    assert response["error"]["code"] == "invalid_request", response
    desktop_helper.close_stdin()
    assert await desktop_helper.wait() == 0


async def test_delete_refuses_a_symlinked_session_directory(
    tmp_path: Path,
    session_history_store: FilesystemSessionHistoryStore,
    desktop_helper,
) -> None:
    """A symlink planted at the session's path is refused and its target survives."""
    session_id: str = str(uuid4())
    outside: Path = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("untouched", encoding="utf-8")
    session_history_store.root.mkdir(parents=True, exist_ok=True)
    (session_history_store.root / session_id).symlink_to(outside, target_is_directory=True)

    response = await request_delete(desktop_helper, session_id=session_id)

    assert response["outcome"] == "error"
    assert response["error"]["code"] == "session_not_found", response
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "untouched"
    desktop_helper.close_stdin()
    assert await desktop_helper.wait() == 0


async def make_sidebar(*, history_store: FilesystemSessionHistoryStore, parent_id: str, workdir: Path) -> str:
    """Create one stored sidebar discussion under ``parent_id`` and return its id."""
    from src.agents.slo_agent.history.dao import SidebarSessionDAO

    sidebar_id: str = str(uuid4())
    await history_store.ensure_session(
        session_id=sidebar_id,
        workdir=workdir,
        model_name="model-x",
        parent_session_id=parent_id,
        session_role="sub_agent",
        sidebar=SidebarSessionDAO(sidebar_subject="why", reasoning_level="medium"),
    )
    return sidebar_id


async def test_desktop_hides_sidebars_but_deletes_with_parent(
    tmp_path: Path,
    session_history_store: FilesystemSessionHistoryStore,
    lease_store: SessionOwnershipLeaseStore,
    channel_gateway: ChannelGateway,
    desktop_helper,
) -> None:
    """Sidebars are hidden from the list, follow a running parent, and cascade with a stopped one."""
    stopped_id: str = str(uuid4())
    running_id: str = str(uuid4())
    for session_id in (stopped_id, running_id):
        await register_session_metadata(
            history_store=session_history_store, session_id=session_id, workdir=tmp_path
        )
    stopped_sidebar: str = await make_sidebar(
        history_store=session_history_store, parent_id=stopped_id, workdir=tmp_path
    )
    running_sidebar: str = await make_sidebar(
        history_store=session_history_store, parent_id=running_id, workdir=tmp_path
    )
    await open_live_signals(lease_store=lease_store, gateway=channel_gateway, session_id=running_id)

    listing = await desktop_helper.request(operation="list_sessions")
    listed = {item["session_id"] for item in listing["payload"]["sessions"]}
    assert {stopped_id, running_id} <= listed
    assert not {stopped_sidebar, running_sidebar} & listed

    for target in (running_sidebar, running_id):
        response = await request_delete(desktop_helper, session_id=target)
        assert response["outcome"] == "error"
        assert response["error"]["code"] == "session_is_running", response
    assert (session_history_store.root / running_sidebar / "session.json").is_file()
    assert (session_history_store.root / running_id / "session.json").is_file()

    response = await request_delete(desktop_helper, session_id=stopped_id)
    assert response["outcome"] == "ok", response
    assert sorted(response["payload"]["deleted_session_ids"]) == sorted([stopped_id, stopped_sidebar])
    assert not (session_history_store.root / stopped_sidebar).exists()
    desktop_helper.close_stdin()
    assert await desktop_helper.wait() == 0
