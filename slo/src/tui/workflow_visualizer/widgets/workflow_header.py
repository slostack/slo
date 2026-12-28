"""WorkflowHeader — name the workflow and sum up its agents above the list (spec 124.a.1 §6.7)."""

from __future__ import annotations

from typing import Optional

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.widgets import Static

__all__ = ["WorkflowHeader"]


class WorkflowHeader(Vertical):
    """Show the workflow's name, its counts and, when there is one, a notice.

    The notice has its own row, because the longest one does not fit beside the counts
    in 80 columns.
    """

    def __init__(self) -> None:
        """Create the empty header; the app fills it before the first read returns."""
        super().__init__()
        self._title: Static = Static(id="workflow-title", markup=False)
        self._summary: Static = Static(id="workflow-summary", markup=False)
        self._notice: Static = Static(id="workflow-notice", markup=False)
        self._notice.display = False
        self._painted_values: Optional[tuple[str, str, Optional[str]]] = None

    def compose(self) -> ComposeResult:
        """Yield the title row and the notice row below it."""
        yield Horizontal(self._title, self._summary, id="workflow-title-row")
        yield self._notice

    def show_workflow(self, *, session_label: str, summary: str, notice: Optional[str]) -> None:
        """Paint the three values; the same values again paint nothing.

        WHO: ``WorkflowVisualizerApp`` on mount, after every list paint and when following changes.

        Args:
            session_label (str): Short name of the workflow, painted literally.
            summary (str): Follow state and agent counts for the right edge.
            notice (Optional[str]): Why the rows may be out of date; None hides its row.
        """
        values: tuple[str, str, Optional[str]] = (session_label, summary, notice)
        if values == self._painted_values:
            return
        self._painted_values = values
        self._title.update(Content.assemble(("Slo", "bold $accent"), f" · workflow {session_label}"))
        self._summary.update(summary)
        self._notice.update(notice or "")
        self._notice.display = notice is not None
