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

Refreshes are cheap (spec 123, B11): the row remembers what it painted and a
refresh touches only cells whose text changed, without a layout where the cell
size is fixed, and restyles only when its CSS classes change.
"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, ConfigDict
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.widgets import ListItem, Static

from src.agents.slo_agent.orchestrator.task_preview import TASK_SUMMARY_FALLBACK
from src.tui.workflows.dao import RETAINED_BATCH_TAG, WorkflowSessionRowDAO

__all__ = ["SubAgentFleetRow"]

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
    """Everything one row paints: the text of each cell and the row's CSS classes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    glyph: str
    word: str
    session: str
    label: str
    classes: frozenset[str]

    @classmethod
    def for_row(cls, *, row: WorkflowSessionRowDAO) -> _RowPaintDAO:
        """Derive the painted text and classes of one snapshot row.

        Args:
            row (WorkflowSessionRowDAO): Row being painted.

        Returns:
            _RowPaintDAO: The row's cell texts and CSS classes.
        """
        summary_class: frozenset[str] = frozenset({"-summary"} if row.sub_agent_counts is not None else ())
        return cls(
            glyph=_STATUS_GLYPHS.get(row.status, "·"),
            word=row.status,
            session=row.key.session_id + ": ",
            label=cls._label_for_row(row=row),
            classes=frozenset({_STATUS_CLASSES.get(row.status, "-idle")}) | summary_class,
        )

    @staticmethod
    def _label_for_row(*, row: WorkflowSessionRowDAO) -> str:
        """Choose the summary counts, the parent label or the safe capped task preview.

        Args:
            row (WorkflowSessionRowDAO): Row being painted.

        Returns:
            str: The row's summary label for a summary line, ``Orchestrator`` for the
                parent, else the TaskPreview label or the fixed fallback when nothing
                displayable remains.
        """
        summary_label: Optional[str] = row.summary_label
        if summary_label is not None:
            return summary_label
        if row.role == "orchestrator":
            return ORCHESTRATOR_LABEL + (f" {RETAINED_BATCH_TAG}" if row.retained_batch else "")
        return row.task_summary or TASK_SUMMARY_FALLBACK


class SubAgentFleetRow(ListItem):
    """Present one immutable workflow row without interpreting its authority."""

    def __init__(self, *, row: WorkflowSessionRowDAO) -> None:
        """Bind and paint a snapshot row when the panel creates a list item.

        WHO: ``SubAgentFleetPanel`` when a snapshot changes the row keys.
        WHEN: Before the row is mounted; the cells start with their final text.

        Args:
            row (WorkflowSessionRowDAO): Display-only identity and task data.
        """
        self._paint: _RowPaintDAO = _RowPaintDAO.for_row(row=row)
        super().__init__(classes=" ".join(sorted(self._paint.classes)))
        self.row: WorkflowSessionRowDAO = row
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

    def apply_row(self, *, row: WorkflowSessionRowDAO) -> None:
        """Repaint only what changed during a panel refresh, keeping the widget.

        WHO: ``SubAgentFleetPanel`` for a same-key snapshot.
        WHEN: On every snapshot whose key order is unchanged; a row that paints
            the same as before costs no repaint, restyle or layout.

        Args:
            row (WorkflowSessionRowDAO): Same-key replacement snapshot row.
        """
        self.row = row
        current_row_paint: _RowPaintDAO = _RowPaintDAO.for_row(row=row)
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
