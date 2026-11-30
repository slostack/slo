"""``slo run`` records its session lineage when the session is created (113.a.2.12 §3, acceptance A1).

Journey: a real ``HeadlessRunner`` builds a real ``SloAgentSession`` over the real filesystem history store
and the faux provider, then the test reads ``session.json`` back. The environment a pool child receives
comes from the real ``build_headless_child_env``. The only seams used are the runner's own session-preparer
hook (it passes the runner's config to the real session) and a real channel gateway for ``--notify-session``.
"""

from __future__ import annotations

import io
import logging
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage

from src.agents.providers.faux import FauxChatModel
from src.agents.slo_agent.agent import SloAgent
from src.agents.slo_agent.history.dao import SessionHistoryMetadataDAO
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.agents.slo_agent.orchestrator.spawn_env import PARENT_SESSION_ID_ENV, build_headless_child_env
from src.agents.slo_agent.sessions.dao import SessionConfigDAO
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.channels.gateway import ChannelGateway
from src.channels.repository import ChannelRepository
from src.cli.headless import HeadlessRunner

INVALID_PARENT_LOG_MESSAGE: str = "session_parent_invalid"
NON_CANONICAL_SESSION_ID: str = "orch-named-session"
ABSENT_MARKER: str = "<absent>"
PRINT_ENV_VALUE_SCRIPT: str = (
    "import os, sys; sys.stdout.write(os.environ.get(sys.argv[1], '<absent>'))"
)
"""Child-process script that prints one environment value, or ``<absent>`` when it is not set."""

SessionPreparer = Callable[[SessionConfigDAO], Awaitable[SloAgentSession]]


@pytest.fixture
async def channel_gateway(tmp_path: Path) -> AsyncIterator[ChannelGateway]:
    """Open a real channel gateway on a temp database for the ``--notify-session`` run."""
    repository: ChannelRepository = ChannelRepository(db_path=tmp_path / "channels.db")
    await repository.open()
    gateway: ChannelGateway = ChannelGateway(repository=repository)
    try:
        yield gateway
    finally:
        await gateway.close()


def _session_preparer(*, workdir: Path, history_root: Path) -> SessionPreparer:
    """Return a preparer that builds the real session from the config the runner hands it.

    Args:
        workdir (Path): Workdir of the run.
        history_root (Path): Root of the real filesystem history store.

    Returns:
        SessionPreparer: Async preparer matching the runner's seam.
    """

    async def prepare(config: SessionConfigDAO) -> SloAgentSession:
        assert config.session_id is not None
        return SloAgentSession(
            workdir=workdir,
            session_id=config.session_id,
            config=config,
            agent=SloAgent(
                llm=FauxChatModel(
                    responses=[AIMessage(content="first answer"), AIMessage(content="second answer")]
                ),
                cwd=str(workdir),
                tools=[],
            ),
            history_store=FilesystemSessionHistoryStore(root=history_root),
            enable_history=True,
        )

    return prepare


async def _run_headless(
    *,
    tmp_path: Path,
    session_id: str,
    channel_gateway: ChannelGateway,
    notify_session_id: str | None = None,
) -> int:
    """Run one prompt through the real headless runner and return its exit code.

    Args:
        tmp_path (Path): Test temp directory holding the workdir and history root.
        session_id (str): Session the run creates or resumes.
        channel_gateway (ChannelGateway): Real gateway for the notify path.
        notify_session_id (str | None): Value of ``--notify-session``, when given.

    Returns:
        int: The run's POSIX exit code.
    """
    history_root: Path = tmp_path / "history"
    runner: HeadlessRunner = HeadlessRunner(
        config=SessionConfigDAO(
            workdir=tmp_path,
            enable_history=True,
            history_root=history_root,
            session_id=session_id,
        ),
        notify_session_id=notify_session_id,
        session_preparer=_session_preparer(workdir=tmp_path, history_root=history_root),
        output_stream=io.StringIO(),
        history_root=history_root,
        channel_gateway=channel_gateway,
    )
    return await runner.invoke(prompt="hello")


async def _read_metadata(*, tmp_path: Path, session_id: str) -> SessionHistoryMetadataDAO:
    """Read the persisted ``session.json`` of one run from the real history store."""
    return await FilesystemSessionHistoryStore(root=tmp_path / "history").read_metadata(session_id=session_id)


class TestHeadlessRunRecordsLineage:
    """A ``slo run`` started by hand or with ``--notify-session``."""

    async def test_notify_session_run_is_a_headless_child_of_that_session(
        self, tmp_path: Path, channel_gateway: ChannelGateway, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--notify-session`` with a canonical UUID writes ``headless`` and that parent into ``session.json``."""
        monkeypatch.delenv(PARENT_SESSION_ID_ENV, raising=False)
        session_id: str = str(uuid4())
        notify_session_id: str = str(uuid4())

        exit_code: int = await _run_headless(
            tmp_path=tmp_path,
            session_id=session_id,
            channel_gateway=channel_gateway,
            notify_session_id=notify_session_id,
        )

        metadata = await _read_metadata(tmp_path=tmp_path, session_id=session_id)
        assert exit_code == 0
        assert (metadata.session_role, metadata.parent_session_id) == ("headless", notify_session_id)

    async def test_plain_run_is_a_headless_root_with_no_parent(
        self, tmp_path: Path, channel_gateway: ChannelGateway, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A run with no notify session and no pool environment writes ``headless`` and no parent."""
        monkeypatch.delenv(PARENT_SESSION_ID_ENV, raising=False)
        session_id: str = str(uuid4())

        exit_code: int = await _run_headless(
            tmp_path=tmp_path, session_id=session_id, channel_gateway=channel_gateway
        )

        metadata = await _read_metadata(tmp_path=tmp_path, session_id=session_id)
        assert exit_code == 0
        assert (metadata.session_role, metadata.parent_session_id) == ("headless", None)

    async def test_non_canonical_notify_session_is_dropped_and_the_run_still_succeeds(
        self,
        tmp_path: Path,
        channel_gateway: ChannelGateway,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A slug ``--notify-session`` never fails the run; it is stored as no parent and logged once."""
        monkeypatch.delenv(PARENT_SESSION_ID_ENV, raising=False)
        caplog.set_level(logging.WARNING)
        session_id: str = str(uuid4())

        exit_code: int = await _run_headless(
            tmp_path=tmp_path,
            session_id=session_id,
            channel_gateway=channel_gateway,
            notify_session_id=NON_CANONICAL_SESSION_ID,
        )

        metadata = await _read_metadata(tmp_path=tmp_path, session_id=session_id)
        invalid_warnings: list[logging.LogRecord] = [
            record for record in caplog.records if record.getMessage() == INVALID_PARENT_LOG_MESSAGE
        ]
        assert exit_code == 0
        assert (metadata.session_role, metadata.parent_session_id) == ("headless", None)
        assert len(invalid_warnings) == 1


class TestPoolChildRunRecordsSubAgentLineage:
    """A run launched by the sub-agent pool, using the environment the pool builds for it."""

    async def test_pool_child_environment_makes_the_run_a_sub_agent_of_its_orchestrator(
        self, tmp_path: Path, channel_gateway: ChannelGateway, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The child environment built for an orchestrator's child writes ``sub_agent`` and that parent."""
        orchestrator_session_id: str = str(uuid4())
        child_session_id: str = str(uuid4())
        child_environment: dict[str, str] = build_headless_child_env(
            extra={PARENT_SESSION_ID_ENV: orchestrator_session_id}
        )
        for name, value in child_environment.items():
            monkeypatch.setenv(name, value)

        exit_code: int = await _run_headless(
            tmp_path=tmp_path, session_id=child_session_id, channel_gateway=channel_gateway
        )

        metadata = await _read_metadata(tmp_path=tmp_path, session_id=child_session_id)
        assert exit_code == 0
        assert (metadata.session_role, metadata.parent_session_id) == ("sub_agent", orchestrator_session_id)

    async def test_non_canonical_pool_parent_keeps_the_sub_agent_role_with_no_parent(
        self,
        tmp_path: Path,
        channel_gateway: ChannelGateway,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A pool child whose orchestrator id is a slug runs normally as a sub-agent with no parent."""
        caplog.set_level(logging.WARNING)
        child_session_id: str = str(uuid4())
        child_environment: dict[str, str] = build_headless_child_env(
            extra={PARENT_SESSION_ID_ENV: NON_CANONICAL_SESSION_ID}
        )
        for name, value in child_environment.items():
            monkeypatch.setenv(name, value)

        exit_code: int = await _run_headless(
            tmp_path=tmp_path, session_id=child_session_id, channel_gateway=channel_gateway
        )

        metadata = await _read_metadata(tmp_path=tmp_path, session_id=child_session_id)
        invalid_warnings: list[logging.LogRecord] = [
            record for record in caplog.records if record.getMessage() == INVALID_PARENT_LOG_MESSAGE
        ]
        assert exit_code == 0
        assert (metadata.session_role, metadata.parent_session_id) == ("sub_agent", None)
        assert len(invalid_warnings) == 1


class TestResumedRunKeepsLineage:
    """A resumed session keeps the lineage it was created with, whatever the resuming run is given."""

    async def test_resumed_child_keeps_the_lineage_written_at_creation(
        self, tmp_path: Path, channel_gateway: ChannelGateway, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A second run of the same session, without the pool environment, leaves ``sub_agent`` and its parent."""
        orchestrator_session_id: str = str(uuid4())
        child_session_id: str = str(uuid4())
        for name, value in build_headless_child_env(
            extra={PARENT_SESSION_ID_ENV: orchestrator_session_id}
        ).items():
            monkeypatch.setenv(name, value)
        await _run_headless(tmp_path=tmp_path, session_id=child_session_id, channel_gateway=channel_gateway)

        monkeypatch.delenv(PARENT_SESSION_ID_ENV, raising=False)
        exit_code: int = await _run_headless(
            tmp_path=tmp_path, session_id=child_session_id, channel_gateway=channel_gateway
        )

        metadata = await _read_metadata(tmp_path=tmp_path, session_id=child_session_id)
        assert exit_code == 0
        assert (metadata.session_role, metadata.parent_session_id) == ("sub_agent", orchestrator_session_id)


class TestPoolParentIdIsConsumedAndNotInherited:
    """A pool child reads its orchestrator id once; no process it starts later inherits that id."""

    async def test_pool_parent_id_is_removed_from_the_environment_after_the_run_reads_it(
        self, tmp_path: Path, channel_gateway: ChannelGateway, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A child's own ``slo run`` subprocess sees no ``SLO_PARENT_SESSION_ID``, and the lineage is unchanged."""
        orchestrator_session_id: str = str(uuid4())
        child_session_id: str = str(uuid4())
        monkeypatch.setenv(PARENT_SESSION_ID_ENV, orchestrator_session_id)

        exit_code: int = await _run_headless(
            tmp_path=tmp_path, session_id=child_session_id, channel_gateway=channel_gateway
        )
        inherited_value: str = subprocess.run(
            [sys.executable, "-c", PRINT_ENV_VALUE_SCRIPT, PARENT_SESSION_ID_ENV],
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            check=True,
        ).stdout

        metadata = await _read_metadata(tmp_path=tmp_path, session_id=child_session_id)
        assert exit_code == 0
        assert PARENT_SESSION_ID_ENV not in os.environ
        assert inherited_value == ABSENT_MARKER
        assert (metadata.session_role, metadata.parent_session_id) == ("sub_agent", orchestrator_session_id)
