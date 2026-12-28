"""WorkflowVisualizerSource — what the visualizer knows about its one workflow (spec 124.a.1 §5.3).

It reads through the shared ``WorkflowVisualizerLoader`` and keeps what one read alone
cannot give: the order agents were first seen in, agents a later read no longer names,
and the last good rows when the files cannot be read. It owns no timer and paints nothing.
"""

from __future__ import annotations

import asyncio
import time
from typing import Optional

from src.agents.slo_agent.orchestrator.context_dao import SpawnContextDAO
from src.agents.slo_agent.orchestrator.dao import TERMINAL_STATUSES
from src.tui.workflow_visualizer.dao import AgentDetailsDAO, AgentErrorOutputDAO
from src.tui.workflow_visualizer_loader import (
    GROUP_UNAVAILABLE_NOTICE,
    ChildSessionSummaryDAO,
    WorkflowDataDAO,
    WorkflowSessionNotFoundError,
    WorkflowVisualizerLoader,
)
from src.tui.workflows.dao import (
    SessionProgressSnapshotDAO,
    WorkflowSessionKeyDAO,
    WorkflowSessionRowDAO,
    WorkflowSessionSnapshotDAO,
)

__all__ = ["WorkflowVisualizerSource"]


class WorkflowVisualizerSource:
    """Read one workflow for the visualizer; implements WorkflowProgressSource.

    Invariants: ``_rows`` holds every agent ever read, in display order, and changes only
    after a good read; ``_listed_rows`` is exactly what the latest snapshot returned.
    """

    def __init__(self, *, loader: WorkflowVisualizerLoader) -> None:
        """Bind the loader of one workflow without reading it.

        Args:
            loader (WorkflowVisualizerLoader): Loader configured with the session reference.
        """
        self._loader: WorkflowVisualizerLoader = loader
        # A dictionary keeps insertion order, which is the display order.
        self._rows: dict[WorkflowSessionKeyDAO, WorkflowSessionRowDAO] = {}
        self._listed_rows: tuple[WorkflowSessionRowDAO, ...] = ()
        self._is_workflow_finished: bool = False
        self._latest_data: Optional[WorkflowDataDAO] = None
        self._child_summaries: dict[str, ChildSessionSummaryDAO] = {}

    @property
    def is_workflow_finished(self) -> bool:
        """Return whether the last good read found that nothing in the workflow can change any more.

        Only a detached orchestrator reports its own state. An attached one is a chat that may
        take another turn, so its workflow never finishes.
        """
        return self._is_workflow_finished

    async def load_session_snapshot(self) -> WorkflowSessionSnapshotDAO:
        """Return every known agent, or the last good rows with a notice; unreadable files never raise.

        WHO: ``WorkflowProgressCoordinator``, on every refresh.

        Returns:
            WorkflowSessionSnapshotDAO: Rows in the order the agents were first seen.
        """
        try:
            data: WorkflowDataDAO = await self._read_workflow()
            self._remember_data(data=data)
            rows: list[WorkflowSessionRowDAO] = self._build_rows(data=data)
        except WorkflowSessionNotFoundError as error:
            return self._list_rows(rows=(), notice=str(error))
        except (OSError, ValueError):
            return self._list_last_good_rows(notice=GROUP_UNAVAILABLE_NOTICE)
        if data.availability == "available":
            self._remember_rows(rows=rows)
            self._is_workflow_finished = self._has_workflow_ended(data=data, rows=rows)
            return self._list_rows(rows=tuple(self._rows.values()), notice=None)
        if self._rows:
            return self._list_last_good_rows(notice=data.notice)
        # The loader still read the orchestrator, so it can be listed and previewed alone.
        return self._list_rows(rows=tuple(rows), notice=data.notice)

    async def load_session_progress(self, *, key: WorkflowSessionKeyDAO) -> SessionProgressSnapshotDAO:
        """Read one listed agent's transcript; only a sub-agent's can be final.

        WHO: ``WorkflowProgressCoordinator``, for the previewed agent or the open dialog's.

        Args:
            key (WorkflowSessionKeyDAO): Agent the latest snapshot listed.

        Returns:
            SessionProgressSnapshotDAO: Bounded progress, or an ``unavailable`` snapshot with a notice.

        Raises:
            ValueError: When the latest snapshot did not list the agent.
        """
        row: Optional[WorkflowSessionRowDAO] = next(
            (row for row in self._listed_rows if row.key == key), None
        )
        if row is None:
            raise ValueError(f"agent is not listed: {key.session_id}")
        snapshot: SessionProgressSnapshotDAO = await self._loader.load_session_progress(row=row)
        if key.is_parent:
            # A second turn keeps the run ID, so a final read would freeze the preview (§5.7).
            return snapshot.model_copy(update={"final_read_complete": False})
        return snapshot

    async def load_error_output(self, *, key: WorkflowSessionKeyDAO) -> AgentErrorOutputDAO:
        """Read one agent's captured stderr; no lines when there is nothing readable.

        WHO: ``WorkflowVisualizerApp``, only while the error output is shown.

        Args:
            key (WorkflowSessionKeyDAO): Agent whose error output is wanted.

        Returns:
            AgentErrorOutputDAO: Every captured line, in the order written.
        """
        try:
            lines: list[str] = await asyncio.to_thread(
                self._loader.load_node_stderr_lines,
                parent_session_id=key.orchestrator_session_id,
                session_id=key.session_id,
            )
        except OSError:  # The loader handles a failed read, but not a path that cannot be looked up.
            return AgentErrorOutputDAO(key=key)
        return AgentErrorOutputDAO(key=key, lines=tuple(lines))

    async def load_agent_details(self, *, key: WorkflowSessionKeyDAO) -> AgentDetailsDAO:
        """Read how one agent was started and, once it ended, why it ended.

        WHO: ``WorkflowVisualizerApp``, only while the details are shown.

        Args:
            key (WorkflowSessionKeyDAO): Agent whose details are wanted.

        Returns:
            AgentDetailsDAO: Known facts; none for an agent no read has named yet.
        """
        if key.is_parent and self._latest_data is not None:
            return AgentDetailsDAO.for_orchestrator(
                key=key,
                orchestrator=self._latest_data.orchestrator,
                orchestrator_context=self._latest_data.orchestrator_context,
            )
        child: Optional[ChildSessionSummaryDAO] = self._child_summaries.get(key.session_id)
        if child is None:
            return AgentDetailsDAO(key=key)
        return AgentDetailsDAO.for_sub_agent(
            key=key,
            child=child,
            spawn_context=await self._load_current_spawn_context(key=key, child=child),
            now_seconds=time.monotonic(),
        )

    async def _load_current_spawn_context(
        self, *, key: WorkflowSessionKeyDAO, child: ChildSessionSummaryDAO
    ) -> Optional[SpawnContextDAO]:
        """Read a sub-agent's launch file, unless it belongs to a previous run of a reused session.

        Args:
            key (WorkflowSessionKeyDAO): Sub-agent whose launch is wanted.
            child (ChildSessionSummaryDAO): Its latest summary, which matched the file to the run.

        Returns:
            Optional[SpawnContextDAO]: The recorded launch; None when missing, unreadable or older.
        """
        if not child.has_spawn_context:
            return None
        return await asyncio.to_thread(
            self._loader.load_spawn_context,
            parent_session_id=key.orchestrator_session_id,
            child_session_id=key.session_id,
        )

    async def _read_workflow(self) -> WorkflowDataDAO:
        """Resolve the reference and read in full once; afterwards make bounded reads."""
        if self._loader.is_session_resolved:
            return await self._loader.load_observation_group()
        return await self._loader.load()

    def _remember_data(self, *, data: WorkflowDataDAO) -> None:
        """Keep the newest facts of every agent, also of one a later read no longer names.

        Args:
            data (WorkflowDataDAO): Result of the read that just returned.
        """
        self._latest_data = data
        self._child_summaries.update({child.session_id: child for child in data.children})

    def _build_rows(self, *, data: WorkflowDataDAO) -> list[WorkflowSessionRowDAO]:
        """Return one row per agent of this read, orchestrator first.

        Args:
            data (WorkflowDataDAO): Workflow just read.

        Returns:
            list[WorkflowSessionRowDAO]: Rows in the loader's order.

        Raises:
            ValueError: When an identity on disk is not valid.
        """
        orchestrator_row: WorkflowSessionRowDAO = WorkflowSessionRowDAO(
            key=WorkflowSessionKeyDAO(
                orchestrator_session_id=data.parent_session_id, session_id=data.parent_session_id
            ),
            role="orchestrator",
            status=data.orchestrator_status,
            dispatch_id=data.run_id,
            task_text="Orchestrator",
            task_text_complete=True,
        )
        return [
            self._tag_error_output(
                row=orchestrator_row,
                has_error_output=data.orchestrator is not None and data.orchestrator.has_error_output,
            ),
            *(
                self._tag_error_output(
                    row=child.build_session_row(orchestrator_session_id=data.parent_session_id),
                    has_error_output=child.has_error_output,
                )
                for child in data.children
            ),
        ]

    @staticmethod
    def _tag_error_output(*, row: WorkflowSessionRowDAO, has_error_output: bool) -> WorkflowSessionRowDAO:
        """Tag a failed agent that wrote error output; any other agent stays untagged.

        Args:
            row (WorkflowSessionRowDAO): Row of the agent.
            has_error_output (bool): Whether its captured stderr has content.

        Returns:
            WorkflowSessionRowDAO: The row with its tag decided.
        """
        return row.model_copy(update={"has_error_output": has_error_output and row.status == "failed"})

    def _remember_rows(self, *, rows: list[WorkflowSessionRowDAO]) -> None:
        """Replace known rows in place, add new ones at the end and mark missing ones stale.

        Args:
            rows (list[WorkflowSessionRowDAO]): Rows of a good read.
        """
        rows_read: dict[WorkflowSessionKeyDAO, WorkflowSessionRowDAO] = {row.key: row for row in rows}
        missing: dict[WorkflowSessionKeyDAO, WorkflowSessionRowDAO] = {
            key: self._as_stale(row=row) for key, row in self._rows.items() if key not in rows_read
        }
        self._rows.update(missing | rows_read)

    @staticmethod
    def _as_stale(*, row: WorkflowSessionRowDAO) -> WorkflowSessionRowDAO:
        """Return the row marked as retained rather than freshly read."""
        return row.model_copy(update={"availability": "stale"})

    @staticmethod
    def _has_workflow_ended(*, data: WorkflowDataDAO, rows: list[WorkflowSessionRowDAO]) -> bool:
        """Return whether the orchestrator reported its own state and every agent of this read ended."""
        reports_own_state: bool = data.orchestrator is not None and data.orchestrator.state != "unknown"
        return reports_own_state and all(row.status in TERMINAL_STATUSES for row in rows)

    def _list_last_good_rows(self, *, notice: Optional[str]) -> WorkflowSessionSnapshotDAO:
        """List every known row as stale; what is known does not change.

        Args:
            notice (Optional[str]): Why the workflow could not be read.

        Returns:
            WorkflowSessionSnapshotDAO: Stale rows, none before the first good read.
        """
        return self._list_rows(
            rows=tuple(self._as_stale(row=row) for row in self._rows.values()), notice=notice
        )

    def _list_rows(
        self, *, rows: tuple[WorkflowSessionRowDAO, ...], notice: Optional[str]
    ) -> WorkflowSessionSnapshotDAO:
        """Return a snapshot and remember its rows, because progress is read for listed rows only.

        Args:
            rows (tuple[WorkflowSessionRowDAO, ...]): Rows in display order.
            notice (Optional[str]): Notice for the header, if any.

        Returns:
            WorkflowSessionSnapshotDAO: The snapshot to paint.
        """
        self._listed_rows = rows
        return WorkflowSessionSnapshotDAO(rows=rows, notice=notice)
