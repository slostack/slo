"""Mounted tests for the transcript widget outside the progress dialog (feature 124 a.1).

The dialog's own journeys stay in ``test_session_progress_screen.py``; these tests
prove that the widget keeps its painting contract for any other owner.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from textual.app import App, ComposeResult

from src.agents.slo_agent.history.transcript import TranscriptEntryDAO
from src.tui.workflows.dao import (
    ProgressViewportDAO,
    SessionProgressAvailability,
    SessionProgressSnapshotDAO,
    WorkflowSessionKeyDAO,
)
from src.tui.workflows.progress_transcript import ProgressTranscript

_KEY: WorkflowSessionKeyDAO = WorkflowSessionKeyDAO(orchestrator_session_id="parent-1", session_id="child-1")


def _snapshot(
    *,
    outputs: tuple[str, ...] = (),
    revision: str = "r1",
    source_generation: str = "capture:1",
    availability: SessionProgressAvailability = "available",
) -> SessionProgressSnapshotDAO:
    """Build one progress snapshot whose tool entries print ``outputs``.

    Args:
        outputs (tuple[str, ...], optional): One tool output per entry. Defaults to ().
        revision (str, optional): Content revision. Defaults to ``"r1"``.
        source_generation (str, optional): Source identity. Defaults to ``"capture:1"``.
        availability (SessionProgressAvailability, optional): Readability. Defaults to ``"available"``.

    Returns:
        SessionProgressSnapshotDAO: Snapshot for ``_KEY``.
    """
    return SessionProgressSnapshotDAO(
        key=_KEY,
        entries=tuple(TranscriptEntryDAO(kind="tool", tool_name="grep", output=text) for text in outputs),
        revision=revision,
        source_generation=source_generation,
        availability=availability,
        observed_at=datetime(2026, 12, 28, tzinfo=timezone.utc).isoformat(),
        task_text="Audit the parser",
        task_text_complete=True,
        status="running",
    )


class _TranscriptHost(App[None]):
    """Hold one transcript without a dialog and record its reset notice changes."""

    def __init__(self) -> None:
        """Create the transcript under test, following the end."""
        super().__init__()
        self.transcript: ProgressTranscript = ProgressTranscript(
            id="agent-preview", viewport=ProgressViewportDAO()
        )
        self.notice_changes: list[bool] = []

    def compose(self) -> ComposeResult:
        """Yield the transcript under test."""
        yield self.transcript

    def on_progress_transcript_reset_notice_changed(
        self, _message: ProgressTranscript.ResetNoticeChanged
    ) -> None:
        """Record whether the notice is visible after each change."""
        self.notice_changes.append(self.transcript.is_reset_notice_visible)


class TestTranscriptOutsideTheDialog:
    """Any owner gets incremental painting and is told when the reset notice changes."""

    async def test_owner_is_told_when_the_reset_notice_appears_and_disappears(self) -> None:
        """A replaced source shows the notice; the reader's next key hides it."""
        app: _TranscriptHost = _TranscriptHost()
        async with app.run_test(size=(80, 24)) as pilot:
            app.transcript.focus()
            app.transcript.apply_snapshot(snapshot=_snapshot(outputs=("one", "two")))
            await pilot.pause()
            assert app.notice_changes == []

            app.transcript.apply_snapshot(
                snapshot=_snapshot(outputs=("three",), revision="r2", source_generation="capture:2")
            )
            await pilot.pause()
            assert app.notice_changes == [True]

            await pilot.press("up")
            await pilot.pause()
            assert app.notice_changes == [True, False]

    @pytest.mark.parametrize("availability", ["stale", "unavailable"])
    async def test_unreadable_snapshot_keeps_the_painted_lines(
        self, availability: SessionProgressAvailability
    ) -> None:
        """A failed read never clears or rewrites what the reader sees."""
        app: _TranscriptHost = _TranscriptHost()
        async with app.run_test(size=(80, 24)) as pilot:
            app.transcript.apply_snapshot(snapshot=_snapshot(outputs=("one", "two")))
            await pilot.pause()
            painted: list[int] = [id(line) for line in app.transcript.lines]
            assert painted

            app.transcript.apply_snapshot(snapshot=_snapshot(revision="", availability=availability))
            await pilot.pause()

            assert [id(line) for line in app.transcript.lines] == painted

    async def test_rewrap_before_the_first_paint_writes_nothing(self) -> None:
        """There is nothing to write again until a snapshot was painted."""
        app: _TranscriptHost = _TranscriptHost()
        async with app.run_test(size=(80, 24)) as pilot:
            app.transcript.rewrap()
            await pilot.pause()

            assert app.transcript.lines == []


class TestSnapshotReadability:
    """The snapshot itself says whether its entries are current content."""

    @pytest.mark.parametrize(
        ("availability", "is_readable"),
        [("available", True), ("empty", True), ("stale", False), ("unavailable", False)],
    )
    def test_is_readable_only_when_available_or_empty(
        self, availability: SessionProgressAvailability, is_readable: bool
    ) -> None:
        """Only a fresh read, with or without entries, may replace painted content."""
        assert _snapshot(availability=availability).is_readable is is_readable
