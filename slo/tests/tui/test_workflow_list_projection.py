"""Tests for the display rules of the workflow session list (spec 123)."""

from __future__ import annotations

import pytest

from src.tui.workflows.dao import SubAgentCountsDAO


@pytest.mark.parametrize(
    ("counts", "expected_text"),
    [
        (
            SubAgentCountsDAO(running=6, queued=2, done=3, failed=1),
            "6 sub-agents running · 2 queued · 3 done · 1 failed · Enter: open visualizer",
        ),
        (SubAgentCountsDAO(running=1), "1 sub-agent running · Enter: open visualizer"),
        (SubAgentCountsDAO(queued=2, done=4), "2 queued · 4 done · Enter: open visualizer"),
        (SubAgentCountsDAO(), "Enter: open visualizer"),
    ],
)
def test_summary_label_shows_only_nonzero_counts(counts: SubAgentCountsDAO, expected_text: str) -> None:
    """The label names every nonzero total and always offers the visualizer."""
    assert counts.as_text() == expected_text
