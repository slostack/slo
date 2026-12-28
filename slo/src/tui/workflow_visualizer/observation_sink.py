"""VisualizerObservationSink — send each observation result to the list, the app and the pane.

The shared list adapter knows neither the visualizer's header nor its pane, because the
main app has none. This sink passes every event to that adapter first and then on (124.a.1 §6.6).
"""

from __future__ import annotations

from collections.abc import Callable

from src.tui.components.workflow_progress.events import (
    ProgressUpdatedDAO,
    SessionsUpdatedDAO,
    WorkflowProgressUpdate,
)
from src.tui.workflow_visualizer.widgets.agent_pane import AgentPane
from src.tui.workflows.dao import WorkflowSessionKeyDAO, WorkflowSessionSnapshotDAO
from src.tui.workflows.progress_coordinator import WorkflowProgressSink

__all__ = ["VisualizerObservationSink"]


class VisualizerObservationSink:
    """Fan one observation out to its viewers; implements WorkflowProgressSink."""

    def __init__(
        self,
        *,
        list_sink: WorkflowProgressSink,
        pane: AgentPane,
        sessions_painted: Callable[[WorkflowSessionSnapshotDAO], None],
    ) -> None:
        """Bind the three receivers without delivering anything.

        Args:
            list_sink (WorkflowProgressSink): Shared adapter that paints the list and dialogs.
            pane (AgentPane): Lower pane that previews the highlighted agent.
            sessions_painted (Callable[[WorkflowSessionSnapshotDAO], None]): Called with the
                snapshot once the list shows it.
        """
        self._list_sink: WorkflowProgressSink = list_sink
        self._pane: AgentPane = pane
        self._sessions_painted: Callable[[WorkflowSessionSnapshotDAO], None] = sessions_painted

    def open_progress(self, *, key: WorkflowSessionKeyDAO) -> bool:
        """Return whether the shared adapter opened a dialog for this agent.

        Args:
            key (WorkflowSessionKeyDAO): Agent to open.
        """
        return self._list_sink.open_progress(key=key)

    async def handle(self, *, event: WorkflowProgressUpdate) -> None:
        """Deliver one result to the list or dialog first, then to the header or the pane.

        Args:
            event (WorkflowProgressUpdate): Result of one observation read.
        """
        await self._list_sink.handle(event=event)
        if isinstance(event, SessionsUpdatedDAO):
            self._sessions_painted(event.snapshot)
        elif isinstance(event, ProgressUpdatedDAO):
            await self._pane.apply_progress(snapshot=event.snapshot)

    async def reset(self) -> None:
        """Clear the shared adapter's transient presentation."""
        await self._list_sink.reset()

    async def close(self) -> None:
        """Close the shared adapter."""
        await self._list_sink.close()
