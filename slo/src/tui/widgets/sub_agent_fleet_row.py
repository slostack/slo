"""One literal row of the workflow session list (feature 94 a.2).

``SubAgentFleetRow`` is a native ``ListItem`` holding separate status glyph,
status word, session, and task cells. The status word (``running``,
``completed``…) is always shown so lifecycle never depends on colour alone. The
stored ``WorkflowSessionRowDAO``, never the rendered text, supplies identity, so
visual clipping cannot change the selected session. The
row has no execution authority; it restyles the existing session/task data only.

A summary line (spec 123) is an orchestrator row carrying ``sub_agent_counts``:
its label is the row's ``summary_label`` (a retained batch's line starts with
``[retained batch]``), and the stylesheet shortens its session cell so the
counts stay readable beside a UUID on an 80-column line.

``PinnedOrchestratorLine`` paints the same cells above the list while the
orchestrator's own row is scrolled out of view. Both build on ``FleetRowLine``,
so the two can never format one workflow differently.

Refreshes are cheap (spec 123, B11): the line remembers what it painted and a
refresh touches only cells whose text changed, without a layout where the cell
size is fixed, and restyles only when its CSS classes change.
"""

from __future__ import annotations

from typing import Literal, Optional, TypeAlias

from pydantic import BaseModel, ConfigDict, Field
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.message import Message
from textual.widget import Widget
from textual.widgets import ListItem, Static

from src.agents.slo_agent.orchestrator.task_preview import TASK_SUMMARY_FALLBACK
from src.tui.workflows.dao import (
    ERROR_OUTPUT_TAG,
    RETAINED_BATCH_TAG,
    WorkflowSessionKeyDAO,
    WorkflowSessionRowDAO,
)

__all__ = ["FleetRowLine", "PinnedOrchestratorLine", "SessionLabel", "SubAgentFleetRow"]

SessionLabel: TypeAlias = Literal["full", "short"]
"""How a row names its session; the full ID always stays in the row object."""

_SHORT_SESSION_ID_LENGTH: int = 8
"""Characters of a sub-agent's ID that a ``short`` session label paints."""

ORCHESTRATOR_LABEL: str = "Orchestrator"
"""Exact label of the parent row; its task text is never shown in the list."""


_STATUS_GLYPHS: dict[str, str] = {"running": "◍", "completed": "●", "failed": "✕", "aborted": "✕"}
"""Compact glyph per status; any other status paints ``·``."""

_STATUS_CLASSES: dict[str, str] = {
    "running": "-running",
    "completed": "-completed",
    "failed": "-failed",
    "aborted": "-aborted",
}
"""CSS status class per status; any other status is ``-idle``."""


class _RowPaintDAO(BaseModel):
    """Everything one row paints: the text of each cell and the row's CSS classes.

    The defaults paint an empty line, before a pinned line first shows a row.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    glyph: str = Field(default="", description="Status glyph cell.")
    word: str = Field(default="", description="Status word cell.")
    session: str = Field(default="", description="Session id cell, with its separator.")
    label: str = Field(default="", description="Task, parent or summary-count cell.")
    classes: frozenset[str] = Field(
        default=frozenset(), description="CSS classes of the row's status and summary form."
    )

    @classmethod
    def for_row(cls, *, row: WorkflowSessionRowDAO, session_label: SessionLabel) -> _RowPaintDAO:
        """Derive the painted text and classes of one snapshot row.

        Args:
            row (WorkflowSessionRowDAO): Row being painted.
            session_label (SessionLabel): How the row names its session.

        Returns:
            _RowPaintDAO: The row's cell texts and CSS classes.
        """
        summary_class: frozenset[str] = frozenset({"-summary"} if row.sub_agent_counts is not None else ())
        return cls(
            glyph=_STATUS_GLYPHS.get(row.status, "·"),
            word=row.status,
            session=cls._session_for_row(row=row, session_label=session_label),
            label=cls._label_for_row(row=row),
            classes=frozenset({_STATUS_CLASSES.get(row.status, "-idle")}) | summary_class,
        )

    @staticmethod
    def _session_for_row(*, row: WorkflowSessionRowDAO, session_label: SessionLabel) -> str:
        """Name the row's session, with its separator.

        Args:
            row (WorkflowSessionRowDAO): Row being painted.
            session_label (SessionLabel): How the row names its session.

        Returns:
            str: The whole ID for ``full``. For ``short``, the first characters of a
                sub-agent's ID and nothing for the orchestrator, whose label names it.
        """
        if session_label == "full":
            return f"{row.key.session_id}: "
        if row.role == "orchestrator":
            return ""
        return f"{row.key.session_id[:_SHORT_SESSION_ID_LENGTH]}: "

    @staticmethod
    def _label_for_row(*, row: WorkflowSessionRowDAO) -> str:
        """Choose the summary counts, the parent label or the safe capped task preview.

        Args:
            row (WorkflowSessionRowDAO): Row being painted.

        Returns:
            str: The row's summary label for a summary line, ``Orchestrator`` for the
                parent, else the TaskPreview label or the fixed fallback when nothing
                displayable remains. Except on a summary line, ``[error output]`` comes
                first when the row carries it.
        """
        summary_label: Optional[str] = row.summary_label
        if summary_label is not None:
            return summary_label
        error_tag: str = f"{ERROR_OUTPUT_TAG} " if row.has_error_output else ""
        if row.role == "orchestrator":
            retained_tag: str = f" {RETAINED_BATCH_TAG}" if row.retained_batch else ""
            return error_tag + ORCHESTRATOR_LABEL + retained_tag
        return error_tag + (row.task_summary or TASK_SUMMARY_FALLBACK)


class FleetRowLine(Widget):
    """Paint one workflow row's cells in one line and repaint only what changed."""

    def __init__(self, *, paint: _RowPaintDAO, session_label: SessionLabel) -> None:
        """Create the cells with their first text.

        Args:
            paint (_RowPaintDAO): What the line paints until the next repaint.
            session_label (SessionLabel): How every later repaint names the session.
        """
        self._paint: _RowPaintDAO = paint
        self._session_label: SessionLabel = session_label
        super().__init__(classes=" ".join(("fleet-row-line", *sorted(paint.classes))))
        self._status_glyph: Static = Static(
            content=self._paint.glyph, markup=False, classes="fleet-row-status"
        )
        self._status_word: Static = Static(
            content=self._paint.word, markup=False, classes="fleet-row-status-word"
        )
        self._session_id: Static = Static(
            content=self._paint.session, markup=False, classes="fleet-row-session fleet-row-meta"
        )
        self._task_label: Static = Static(
            content=self._paint.label, markup=False, classes="fleet-row-task fleet-row-label"
        )
        self._row_content: Horizontal = Horizontal(
            self._status_glyph,
            self._status_word,
            self._session_id,
            self._task_label,
            classes="fleet-row-content",
        )

    def compose(self) -> ComposeResult:
        """Yield the row's status, identity and task cells in one line."""
        yield self._row_content

    def _repaint(self, *, row: WorkflowSessionRowDAO) -> None:
        """Paint a row; one that paints the same as before costs no repaint, restyle or layout.

        Args:
            row (WorkflowSessionRowDAO): Row the line shows from now on.
        """
        current_row_paint: _RowPaintDAO = _RowPaintDAO.for_row(row=row, session_label=self._session_label)
        if current_row_paint == self._paint:
            return
        self._repaint_cells(previous_row_paint=self._paint, current_row_paint=current_row_paint)
        self._restyle(previous_row_paint=self._paint, current_row_paint=current_row_paint)
        self._paint = current_row_paint

    def _repaint_cells(self, *, previous_row_paint: _RowPaintDAO, current_row_paint: _RowPaintDAO) -> None:
        """Update the cells whose text changed.

        The glyph (2 cells), status word (11 cells) and label (``1fr``, one
        unwrapped line) have fixed sizes, so they skip the layout; only the
        ``auto``-width session cell can change size.

        Args:
            previous_row_paint (_RowPaintDAO): What the row painted until now.
            current_row_paint (_RowPaintDAO): What the row paints from now on.
        """
        cell_changes: tuple[tuple[Static, str, str, bool], ...] = (
            (self._status_glyph, previous_row_paint.glyph, current_row_paint.glyph, False),
            (self._status_word, previous_row_paint.word, current_row_paint.word, False),
            (self._session_id, previous_row_paint.session, current_row_paint.session, True),
            (self._task_label, previous_row_paint.label, current_row_paint.label, False),
        )
        for cell, previous_text, current_text, size_can_change in cell_changes:
            if previous_text != current_text:
                cell.update(content=current_text, layout=size_can_change)

    def _restyle(self, *, previous_row_paint: _RowPaintDAO, current_row_paint: _RowPaintDAO) -> None:
        """Swap the row's status and summary classes in one style update, if they changed.

        Args:
            previous_row_paint (_RowPaintDAO): What the row painted until now.
            current_row_paint (_RowPaintDAO): What the row paints from now on.
        """
        if previous_row_paint.classes == current_row_paint.classes:
            return
        self.remove_class(*(previous_row_paint.classes - current_row_paint.classes), update=False)
        self.add_class(*(current_row_paint.classes - previous_row_paint.classes), update=False)
        self.update_node_styles()


# ListItem comes first: Textual takes a widget's CSS type names from its first base.
class SubAgentFleetRow(ListItem, FleetRowLine):
    """Present one immutable workflow row without interpreting its authority."""

    def __init__(self, *, row: WorkflowSessionRowDAO, session_label: SessionLabel = "full") -> None:
        """Bind and paint a snapshot row when the panel creates a list item.

        WHO: ``SubAgentFleetPanel`` when a snapshot changes the row keys.
        WHEN: Before the row is mounted; the cells start with their final text.

        Args:
            row (WorkflowSessionRowDAO): Display-only identity and task data.
            session_label (SessionLabel, optional): How the row names its session, now and
                after every refresh. Defaults to ``"full"``.
        """
        super().__init__(
            paint=_RowPaintDAO.for_row(row=row, session_label=session_label), session_label=session_label
        )
        self.row: WorkflowSessionRowDAO = row

    def apply_row(self, *, row: WorkflowSessionRowDAO) -> None:
        """Repaint only what changed during a panel refresh, keeping the widget.

        WHO: ``SubAgentFleetPanel`` for a same-key snapshot.
        WHEN: On every snapshot whose key order is unchanged.

        Args:
            row (WorkflowSessionRowDAO): Same-key replacement snapshot row.
        """
        self.row = row
        self._repaint(row=row)


class PinnedOrchestratorLine(FleetRowLine):
    """Repeat an orchestrator's row above the list while that row is scrolled out of view.

    The panel's stylesheet displays it only while the panel pins an orchestrator.
    """

    class Clicked(Message):
        """Report a click on the line, on behalf of the orchestrator row it repeats."""

        def __init__(self, *, key: WorkflowSessionKeyDAO) -> None:
            """Capture the repeated row's identity.

            Args:
                key (WorkflowSessionKeyDAO): Key of the orchestrator row.
            """
            super().__init__()
            self.key: WorkflowSessionKeyDAO = key

    def __init__(self, *, session_label: SessionLabel = "full") -> None:
        """Create the empty line before any orchestrator is pinned.

        Args:
            session_label (SessionLabel, optional): How the line names the orchestrator's
                session, the same as the rows it repeats. Defaults to ``"full"``.
        """
        super().__init__(paint=_RowPaintDAO(), session_label=session_label)
        self._orchestrator_key: Optional[WorkflowSessionKeyDAO] = None

    def show_orchestrator(self, *, row: WorkflowSessionRowDAO) -> None:
        """Repeat an orchestrator row, repainting only the cells that changed.

        WHO: ``SubAgentFleetPanel`` when the list scrolled or its rows changed.

        Args:
            row (WorkflowSessionRowDAO): Orchestrator row that is out of view.
        """
        self._orchestrator_key = row.key
        self._repaint(row=row)

    def on_click(self, event: events.Click) -> None:
        """Report the click with the repeated row's key.

        Args:
            event (events.Click): Click on any cell of the line.
        """
        event.stop()
        if self._orchestrator_key is not None:
            self.post_message(self.Clicked(key=self._orchestrator_key))
