"""Mounted tests for the workflow session list (feature 94 a.2, ticket T07).

``SubAgentFleetPanel`` is a presentation-only snapshot consumer: a heading and
one stable native ``ListView`` of ``SubAgentFleetRow`` items. These tests mount
the panel in a small host app that loads the production ``app.tcss`` so paint,
focus, key, mouse and wheel claims run against real Textual behaviour. Layout
claims that depend on the real editor/usage composition run inside ``SloTUI``.
No test touches files, processes, providers or terminals.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Callable, Optional
from unittest.mock import patch

import pytest
from textual import events, messages, on
from textual.app import App, ComposeResult
from textual.containers import Vertical
from textual.dom import DOMNode
from textual.message import Message
from textual.pilot import Pilot
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import Static, TextArea

from src.tui.theme import SLO_DARK_THEME, SLO_DEFAULT_THEME
from src.tui.widgets.sub_agent_fleet_panel import FleetSessionList, SubAgentFleetPanel
from src.tui.widgets.sub_agent_fleet_row import SubAgentFleetRow
from src.tui.workflows.dao import (
    SubAgentCountsDAO,
    WorkflowSessionKeyDAO,
    WorkflowSessionRowDAO,
    WorkflowSessionSnapshotDAO,
)
from tests.tui.authentication._painted_output import painted_widget_strips

APP_TCSS: Path = Path(__file__).resolve().parents[2] / "src" / "tui" / "app.tcss"
"""Production app stylesheet, loaded by the host for shared layout rules."""

FLEET_TCSS: Path = (
    Path(__file__).resolve().parents[2] / "src" / "tui" / "components" / "workflow_progress" / "css.tcss"
)
"""Production fleet stylesheet (feature 96.f.1); scoped under WorkflowProgressComponent, so
the standalone host wraps the panel in the same selector ancestor."""

ORCHESTRATOR_ID: str = "orch-1"
"""Parent session id shared by every row built in this module."""


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def _row(
    *,
    session_id: str,
    task_text: str = "",
    task_summary: str = "",
    status: str = "running",
    orchestrator_session_id: str = ORCHESTRATOR_ID,
    sub_agent_counts: Optional[SubAgentCountsDAO] = None,
) -> WorkflowSessionRowDAO:
    """Build one presentation row; the parent role follows the key.

    Args:
        session_id (str): Row session id; equal to the parent id for the parent row.
        task_text (str, optional): Task label source. Defaults to ``""``.
        status (str, optional): Display status. Defaults to ``"running"``.
        orchestrator_session_id (str, optional): Parent id. Defaults to ``ORCHESTRATOR_ID``.
        sub_agent_counts (Optional[SubAgentCountsDAO], optional): Summary-view totals for a
            parent row. Defaults to None.

    Returns:
        WorkflowSessionRowDAO: Frozen row.
    """
    key: WorkflowSessionKeyDAO = WorkflowSessionKeyDAO(
        orchestrator_session_id=orchestrator_session_id,
        session_id=session_id,
    )
    return WorkflowSessionRowDAO(
        key=key,
        role="orchestrator" if key.is_parent else "child",
        status=status,
        task_text=task_text,
        task_summary=task_summary,
        task_text_complete=bool(task_text),
        sub_agent_counts=sub_agent_counts,
    )


class _ThemedHost(App[None]):
    """Load the production stylesheets with both Slo themes registered."""

    CSS_PATH = [str(APP_TCSS), str(FLEET_TCSS)]

    def __init__(self) -> None:
        """Register the Slo themes before the stylesheet resolves theme variables."""
        super().__init__()
        self.register_theme(SLO_DEFAULT_THEME)
        self.register_theme(SLO_DARK_THEME)
        self.theme = SLO_DEFAULT_THEME.name


class _RowHost(_ThemedHost):
    """Mount rows directly so the row's paint is tested before the panel exists."""

    def __init__(self, *, rows: list[SubAgentFleetRow]) -> None:
        """Keep the rows to mount.

        Args:
            rows (list[SubAgentFleetRow]): Rows yielded at compose.
        """
        super().__init__()
        self._rows = rows

    def compose(self) -> ComposeResult:
        """Yield rows under the same semantic selector ancestor as production."""
        with WorkflowProgressComponent():
            yield from self._rows


def _painted(*, app: App, widget: Widget) -> str:
    """Return the painted text of one widget, trailing blanks removed.

    Args:
        app (App): Running host app.
        widget (Widget): Widget whose compositor cells are read.

    Returns:
        str: Painted row text.
    """
    return "".join(strip.text for strip in painted_widget_strips(app=app, widget=widget)).strip()


# ---------------------------------------------------------------------------
# SubAgentFleetRow
# ---------------------------------------------------------------------------


def _same_color(*, actual: str, expected: str | None) -> bool:
    """Compare hex colours allowing Textual's 1-step text-alpha blending drift."""
    assert expected is not None
    a = [int(actual.lstrip("#")[i : i + 2], 16) for i in (0, 2, 4)]
    b = [int(expected.lstrip("#")[i : i + 2], 16) for i in (0, 2, 4)]
    return all(abs(x - y) <= 2 for x, y in zip(a, b, strict=True))


@pytest.mark.parametrize("theme_name", ["slo-dark", "slo-default"])
@pytest.mark.asyncio
async def test_running_and_completed_rows_are_visually_distinct(theme_name: str) -> None:
    """Running and completed rows differ in glyph, word and colour in every Slo theme."""
    running = SubAgentFleetRow(row=_row(session_id="child-a", status="running"))
    completed = SubAgentFleetRow(row=_row(session_id="child-b", status="completed"))
    host = _RowHost(rows=[running, completed])
    async with host.run_test(size=(120, 10)) as pilot:
        pilot.app.theme = theme_name
        await pilot.pause()
        assert str(running._status_word.render()) == "running"
        assert str(completed._status_word.render()) == "completed"
        assert running._status_glyph.styles.color != completed._status_glyph.styles.color


def _relative_luminance(hex_color: str) -> float:
    """Return WCAG relative luminance for ``#rrggbb``."""
    channels: list[float] = []
    for index in (0, 2, 4):
        value: float = int(hex_color.lstrip("#")[index : index + 2], 16) / 255
        channels.append(value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def _contrast(*, foreground: str, background: str) -> float:
    """Return the WCAG contrast ratio between two hex colours."""
    high, low = sorted((_relative_luminance(foreground), _relative_luminance(background)), reverse=True)
    return (high + 0.05) / (low + 0.05)


class _ListHost(_ThemedHost):
    """Mount a real ``FleetSessionList`` so native highlight classes apply."""

    def compose(self) -> ComposeResult:
        """Yield an empty session list under the production selector ancestor."""
        with WorkflowProgressComponent():
            yield FleetSessionList()


@pytest.mark.parametrize("theme_name", ["slo-dark", "slo-default"])
@pytest.mark.parametrize("focused", [True, False], ids=["focused", "blurred"])
@pytest.mark.asyncio
async def test_selected_row_uses_theme_band_and_stays_readable(theme_name: str, focused: bool) -> None:
    """The selected row gets the theme selection band and every cell meets WCAG AA."""
    host = _ListHost()
    async with host.run_test(size=(120, 12)) as pilot:
        host.theme = theme_name
        session_list = host.query_one(FleetSessionList)
        statuses: list[str] = ["running", "completed", "failed", "aborted", "pending"]
        await session_list.extend(
            [
                SubAgentFleetRow(
                    row=_row(session_id=f"child-{i}", task_text="t", task_summary="Audit", status=s)
                )
                for i, s in enumerate(statuses)
            ]
        )
        if focused:
            session_list.focus()
        else:
            host.set_focus(None)
        variables = host.current_theme.variables
        expected_band: str = variables["list-selection-bg" if focused else "list-selection-blurred-bg"]
        for index in range(len(statuses)):
            session_list.index = index
            await pilot.pause()
            row = session_list.children[index]
            assert isinstance(row, SubAgentFleetRow)
            band: str = row.styles.background.hex
            assert _same_color(actual=band, expected=expected_band)
            for cell in (row._status_glyph, row._status_word, row._session_id, row._task_label):
                assert _contrast(foreground=cell.styles.color.hex, background=band) >= 4.5, (
                    row.row.status,
                    cell.classes,
                )


class TestSubAgentFleetRow:
    """One status glyph and the unchanged session/task data per snapshot row."""

    @pytest.mark.asyncio
    async def test_child_row_paints_status_session_and_task(self) -> None:
        """A child row paints its literal status, unclipped session id and task."""
        row: SubAgentFleetRow = SubAgentFleetRow(
            row=_row(session_id="child-1", task_text="Audit the parser", task_summary="Audit the parser")
        )

        async with _RowHost(rows=[row]).run_test(size=(120, 10)) as pilot:
            await pilot.pause()
            assert _painted(app=pilot.app, widget=row) == "◍ running    child-1: Audit the parser"
            assert _same_color(actual=row._status_glyph.styles.color.hex, expected=SLO_DEFAULT_THEME.warning)
            assert _same_color(actual=row._status_word.styles.color.hex, expected=SLO_DEFAULT_THEME.warning)
            assert _same_color(
                actual=row._session_id.styles.color.hex, expected=SLO_DEFAULT_THEME.variables["text-dim"]
            )
            assert _same_color(
                actual=row._task_label.styles.color.hex, expected=SLO_DEFAULT_THEME.variables["text-muted"]
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "glyph", "color"),
        [
            ("pending", "·", SLO_DEFAULT_THEME.variables["text-dim"]),
            ("queued", "·", SLO_DEFAULT_THEME.variables["text-dim"]),
            ("running", "◍", SLO_DEFAULT_THEME.warning),
            ("completed", "●", SLO_DEFAULT_THEME.success),
            ("failed", "✕", SLO_DEFAULT_THEME.variables["status-error"]),
            ("aborted", "✕", SLO_DEFAULT_THEME.variables["status-error"]),
        ],
    )
    async def test_status_paints_the_matching_glyph_and_semantic_color(
        self, status: str, glyph: str, color: str
    ) -> None:
        """The status glyph and word share one semantic color per row state."""
        row: SubAgentFleetRow = SubAgentFleetRow(row=_row(session_id="child-state", status=status))

        async with _RowHost(rows=[row]).run_test(size=(120, 10)) as pilot:
            await pilot.pause()
            assert str(row._status_glyph.render()) == glyph
            assert str(row._status_word.render()) == status
            assert _same_color(actual=row._status_glyph.styles.color.hex, expected=color)
            assert _same_color(actual=row._status_word.styles.color.hex, expected=color)
            assert row.row.status == status

    @pytest.mark.asyncio
    async def test_parent_row_label_is_exactly_orchestrator(self) -> None:
        """The parent row ignores task text and paints exactly ``Orchestrator``."""
        row: SubAgentFleetRow = SubAgentFleetRow(
            row=_row(session_id=ORCHESTRATOR_ID, task_text="ignored", status="completed")
        )

        async with _RowHost(rows=[row]).run_test(size=(120, 10)) as pilot:
            await pilot.pause()
            assert _painted(app=pilot.app, widget=row) == f"● completed  {ORCHESTRATOR_ID}: Orchestrator"
            assert _same_color(actual=row._status_glyph.styles.color.hex, expected=SLO_DEFAULT_THEME.success)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "task_text", ["", "   \n\t ", "\x1b\x07\x9b"], ids=["empty", "blank", "controls"]
    )
    async def test_child_without_displayable_task_uses_fallback(self, task_text: str) -> None:
        """Empty, whitespace-only and control-only task text fall back to the fixed label."""
        row: SubAgentFleetRow = SubAgentFleetRow(row=_row(session_id="child-1", task_text=task_text))

        async with _RowHost(rows=[row]).run_test(size=(120, 10)) as pilot:
            await pilot.pause()
            assert (
                _painted(app=pilot.app, widget=row)
                == "◍ running    child-1: Task summary unavailable — open details"
            )

    @pytest.mark.asyncio
    async def test_markup_and_controls_render_literally(self) -> None:
        """Markup stays literal, controls are stripped and whitespace collapses to one line."""
        task_text: str = "[bold]fix[/bold]\n\x1b]8;;http://x\x07 [link] \t done"
        row: SubAgentFleetRow = SubAgentFleetRow(
            row=_row(
                session_id="child-1",
                task_text=task_text,
                task_summary="[bold]fix[/bold] ]8;;http://x [link] done",
            )
        )

        async with _RowHost(rows=[row]).run_test(size=(120, 10)) as pilot:
            await pilot.pause()
            assert _painted(app=pilot.app, widget=row) == (
                "◍ running    child-1: [bold]fix[/bold] ]8;;http://x [link] done"
            )

    @pytest.mark.asyncio
    async def test_long_task_is_capped_at_150_code_points(self) -> None:
        """A 151-code-point task paints 149 code points plus one ellipsis."""
        row: SubAgentFleetRow = SubAgentFleetRow(
            row=_row(
                session_id="child-1", task_text="é" * 151, task_summary="Review multilingual task detail"
            )
        )

        async with _RowHost(rows=[row]).run_test(size=(220, 10)) as pilot:
            await pilot.pause()
            assert (
                _painted(app=pilot.app, widget=row) == "◍ running    child-1: Review multilingual task detail"
            )

    @pytest.mark.asyncio
    async def test_apply_row_updates_label_in_place(self) -> None:
        """A same-key update repaints the same widget and replaces its stored row."""
        row: SubAgentFleetRow = SubAgentFleetRow(
            row=_row(session_id="child-1", task_text="Audit", task_summary="Audit parser rules")
        )
        updated: WorkflowSessionRowDAO = _row(
            session_id="child-1", task_text="Audit", task_summary="Audit parser rules", status="completed"
        )

        async with _RowHost(rows=[row]).run_test(size=(120, 10)) as pilot:
            await pilot.pause()
            row.apply_row(row=updated)
            await pilot.pause()

            assert row.row is updated
            assert _painted(app=pilot.app, widget=row) == "● completed  child-1: Audit parser rules"


# ---------------------------------------------------------------------------
# SubAgentFleetPanel — snapshot application
# ---------------------------------------------------------------------------


def _snapshot(*, session_ids: list[str], status: str = "running") -> WorkflowSessionSnapshotDAO:
    """Build a snapshot with one child row per session id (parent id gets the parent row).

    Args:
        session_ids (list[str]): Row session ids in display order.
        status (str, optional): Status for every row. Defaults to ``"running"``.

    Returns:
        WorkflowSessionSnapshotDAO: Ordered snapshot.
    """
    return WorkflowSessionSnapshotDAO(
        rows=tuple(
            _row(
                session_id=session_id,
                task_text=f"task {session_id}",
                task_summary=f"task {session_id}",
                status=status,
            )
            for session_id in session_ids
        )
    )


def _children(*, count: int) -> list[str]:
    """Return ``count`` child session ids in display order.

    Args:
        count (int): Number of children.

    Returns:
        list[str]: ``child-00`` … ids.
    """
    return [f"child-{index:02d}" for index in range(count)]


def _key(*, session_id: str) -> WorkflowSessionKeyDAO:
    """Return the composite key of one row built by ``_row``.

    Args:
        session_id (str): Row session id.

    Returns:
        WorkflowSessionKeyDAO: Composite key under ``ORCHESTRATOR_ID``.
    """
    return WorkflowSessionKeyDAO(orchestrator_session_id=ORCHESTRATOR_ID, session_id=session_id)


class WorkflowProgressComponent(Vertical):
    """Stand-in carrying the component's type name so fleet selectors match.

    The production fleet stylesheet scopes its selectors under the
    ``WorkflowProgressComponent`` component type; Textual matches type selectors by the
    node's class name, so the standalone host wraps the panel in a same-named
    container rather than importing the real component (which needs an app).
    """


class _PanelHost(_ThemedHost):
    """Editor above one panel, recording every ``SessionSelected`` key."""

    def __init__(self) -> None:
        """Create the editor and panel under test."""
        super().__init__()
        self.editor: TextArea = TextArea()
        self.panel: SubAgentFleetPanel = SubAgentFleetPanel()
        self.selected: list[WorkflowSessionKeyDAO] = []
        self.visualizer_requests: list[str] = []

    def compose(self) -> ComposeResult:
        """Yield the editor first so Tab moves from it into the list.

        The panel stands in for the one a real ``WorkflowProgressComponent`` composes in
        ``SloTUI``; a bare container carries the wrapper type as a class so the
        production fleet selectors (scoped under ``WorkflowProgressComponent``) apply
        exactly as they do to the real composition.
        """
        yield self.editor
        with WorkflowProgressComponent():
            yield self.panel

    @on(SubAgentFleetPanel.SessionSelected)
    def _record_selection(self, event: SubAgentFleetPanel.SessionSelected) -> None:
        """Record the emitted key.

        Args:
            event (SubAgentFleetPanel.SessionSelected): Semantic selection.
        """
        self.selected.append(event.key)

    @on(SubAgentFleetPanel.VisualizerRequested)
    def _record_visualizer_request(self, event: SubAgentFleetPanel.VisualizerRequested) -> None:
        """Record the orchestrator whose visualizer was requested.

        Args:
            event (SubAgentFleetPanel.VisualizerRequested): Summary-line activation.
        """
        self.visualizer_requests.append(event.parent_session_id)


def _list(*, host: _PanelHost) -> FleetSessionList:
    """Return the panel's single mounted list.

    Args:
        host (_PanelHost): Running host.

    Returns:
        FleetSessionList: The list.
    """
    return host.panel.query_one(FleetSessionList)


def _row_widgets(*, host: _PanelHost) -> list[SubAgentFleetRow]:
    """Return the mounted row widgets in display order.

    Args:
        host (_PanelHost): Running host.

    Returns:
        list[SubAgentFleetRow]: Mounted rows.
    """
    return list(_list(host=host).query(SubAgentFleetRow))


def _selected_session(*, host: _PanelHost) -> Optional[str]:
    """Return the highlighted row's session id, or None.

    Args:
        host (_PanelHost): Running host.

    Returns:
        Optional[str]: Highlighted session id.
    """
    item = _list(host=host).highlighted_child
    return item.row.key.session_id if isinstance(item, SubAgentFleetRow) else None


class TestSnapshotApplication:
    """``apply_snapshot`` keeps one list, stable widgets and the selected key."""

    @pytest.mark.asyncio
    async def test_empty_panel_is_hidden(self) -> None:
        """A fresh and an empty-snapshot panel are hidden and hold no rows."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            assert host.panel.display is False
            await host.panel.apply_snapshot(snapshot=WorkflowSessionSnapshotDAO())
            await pilot.pause()
            assert host.panel.display is False
            assert _row_widgets(host=host) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("count", [1, 20])
    async def test_rows_mount_in_snapshot_order_under_heading(self, count: int) -> None:
        """One and twenty rows mount in order under the fixed heading."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await host.panel.apply_snapshot(snapshot=_snapshot(session_ids=_children(count=count)))
            await pilot.pause()

            assert host.panel.display is True
            assert [item.row.key.session_id for item in _row_widgets(host=host)] == _children(count=count)
            heading: Static = host.panel.query_one(".workflow-sessions-heading", Static)
            assert "".join(
                strip.text for strip in painted_widget_strips(app=host, widget=heading)
            ).strip() == ("Ongoing workflow tasks")
            assert _selected_session(host=host) == "child-00"

    @pytest.mark.asyncio
    async def test_same_keys_update_widgets_in_place(self) -> None:
        """Unchanged key order keeps every widget and repaints only the label."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await host.panel.apply_snapshot(snapshot=_snapshot(session_ids=_children(count=3)))
            before: list[SubAgentFleetRow] = _row_widgets(host=host)
            await host.panel.apply_snapshot(
                snapshot=_snapshot(session_ids=_children(count=3), status="completed")
            )
            await pilot.pause()

            after: list[SubAgentFleetRow] = _row_widgets(host=host)
            assert [id(item) for item in after] == [id(item) for item in before]
            assert {item.row.status for item in after} == {"completed"}
            assert _painted(app=host, widget=after[1]) == "● completed  child-01: task child-01"

    @pytest.mark.asyncio
    async def test_added_row_keeps_selected_key(self) -> None:
        """A row inserted before the selection keeps the same key selected."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await host.panel.apply_snapshot(snapshot=_snapshot(session_ids=["child-a", "child-b"]))
            _list(host=host).index = 1
            await pilot.pause()
            await host.panel.apply_snapshot(
                snapshot=_snapshot(session_ids=["child-new", "child-a", "child-b"])
            )
            await pilot.pause()

            assert _selected_session(host=host) == "child-b"
            assert _list(host=host).index == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("remaining", "selected_before", "selected_after"),
        [
            (["child-a", "child-c", "child-d"], 1, "child-c"),
            (["child-a", "child-b"], 3, "child-b"),
        ],
        ids=["next-at-former-index", "clamped-to-last"],
    )
    async def test_removed_selection_falls_back_to_former_index(
        self, remaining: list[str], selected_before: int, selected_after: str
    ) -> None:
        """A vanished selected key selects the row now at its former index, clamped."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await host.panel.apply_snapshot(
                snapshot=_snapshot(session_ids=["child-a", "child-b", "child-c", "child-d"])
            )
            _list(host=host).index = selected_before
            await pilot.pause()
            await host.panel.apply_snapshot(snapshot=_snapshot(session_ids=remaining))
            await pilot.pause()

            assert _selected_session(host=host) == selected_after

    @pytest.mark.asyncio
    async def test_empty_snapshot_hides_populated_panel(self) -> None:
        """Removing every row hides the panel and clears the selection."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await host.panel.apply_snapshot(snapshot=_snapshot(session_ids=_children(count=2)))
            await host.panel.apply_snapshot(snapshot=WorkflowSessionSnapshotDAO())
            await pilot.pause()

            assert host.panel.display is False
            assert _row_widgets(host=host) == []
            assert _list(host=host).index is None

    @pytest.mark.asyncio
    async def test_duplicate_keys_mount_once(self) -> None:
        """A snapshot repeating a key mounts the first occurrence only."""
        host: _PanelHost = _PanelHost()
        first: WorkflowSessionRowDAO = _row(session_id="child-a", task_text="first")
        duplicate: WorkflowSessionRowDAO = _row(session_id="child-a", task_text="second", status="failed")

        async with host.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await host.panel.apply_snapshot(
                snapshot=WorkflowSessionSnapshotDAO(rows=(first, _row(session_id="child-b"), duplicate))
            )
            await pilot.pause()

            assert [item.row for item in _row_widgets(host=host)] == [first, _row(session_id="child-b")]

    @pytest.mark.asyncio
    async def test_snapshot_never_steals_editor_focus(self) -> None:
        """Structural and in-place applications leave focus on the editor."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            host.editor.focus()
            await pilot.pause()
            await host.panel.apply_snapshot(snapshot=_snapshot(session_ids=_children(count=3)))
            await host.panel.apply_snapshot(
                snapshot=_snapshot(session_ids=_children(count=3), status="failed")
            )
            await host.panel.apply_snapshot(snapshot=_snapshot(session_ids=_children(count=5)))
            await pilot.pause()

            assert host.focused is host.editor


# ---------------------------------------------------------------------------
# Navigation — focus-local keys, mouse and wheel
# ---------------------------------------------------------------------------


async def _post_wheel(*, pilot: Pilot, target: FleetSessionList, direction: str) -> None:
    """Deliver one native wheel event to the list and let it settle.

    Pilot has no wheel helper, so the event Textual's driver would forward to the
    widget under the pointer is posted to the list itself.

    Args:
        pilot (Pilot): Active pilot.
        target (FleetSessionList): List under the pointer.
        direction (str): ``up`` or ``down``.
    """
    event_type: type[events.MouseScrollDown] | type[events.MouseScrollUp] = (
        events.MouseScrollDown if direction == "down" else events.MouseScrollUp
    )
    target.post_message(
        event_type(
            widget=target,
            x=1,
            y=1,
            delta_x=0,
            delta_y=1 if direction == "down" else -1,
            button=0,
            shift=False,
            meta=False,
            ctrl=False,
        )
    )
    await pilot.pause()


async def _mounted_panel(
    *, pilot: Pilot, host: _PanelHost, count: int, focus: bool = True
) -> FleetSessionList:
    """Apply ``count`` child rows and optionally focus the list.

    Args:
        pilot (Pilot): Active pilot.
        host (_PanelHost): Running host.
        count (int): Number of child rows.
        focus (bool, optional): Whether to focus the list. Defaults to True.

    Returns:
        FleetSessionList: The populated list.
    """
    await pilot.pause()
    await host.panel.apply_snapshot(snapshot=_snapshot(session_ids=_children(count=count)))
    if focus:
        host.panel.focus_sessions()
    # Two refreshes: the post-layout offset restoration runs one hop behind
    # the native highlight scroll.
    await pilot.pause()
    await pilot.pause()
    return _list(host=host)


class TestNavigation:
    """Native ListView navigation with clamped ends and one semantic selection."""

    @pytest.mark.asyncio
    async def test_up_and_down_are_clamped(self) -> None:
        """Up at the top and Down at the bottom keep the end row selected (no wrap)."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            session_list: FleetSessionList = await _mounted_panel(pilot=pilot, host=host, count=3)
            await pilot.press("up")
            assert session_list.index == 0
            await pilot.press("down", "down", "down", "down")
            assert session_list.index == 2
            await pilot.press("up")
            assert session_list.index == 1

    @pytest.mark.asyncio
    async def test_left_and_right_do_not_change_selection(self) -> None:
        """Left and Right leave the selection and focus unchanged."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            session_list: FleetSessionList = await _mounted_panel(pilot=pilot, host=host, count=3)
            await pilot.press("down")
            await pilot.press("left", "right", "left")

            assert session_list.index == 1
            assert host.focused is session_list
            assert host.selected == []

    @pytest.mark.asyncio
    async def test_tab_enters_and_shift_tab_leaves_the_list(self) -> None:
        """Tab moves from the editor into the list; Shift+Tab returns to the editor."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            session_list: FleetSessionList = await _mounted_panel(
                pilot=pilot, host=host, count=2, focus=False
            )
            host.editor.focus()
            await pilot.pause()
            await pilot.press("tab")
            assert host.focused is session_list
            await pilot.press("shift+tab")
            assert host.focused is host.editor

    @pytest.mark.asyncio
    async def test_empty_panel_is_not_focusable(self) -> None:
        """With zero rows neither ``focus_sessions`` nor Tab reaches the hidden list."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            host.editor.focus()
            host.panel.focus_sessions()
            await pilot.pause()
            assert host.focused is host.editor
            await pilot.press("tab")
            assert host.focused is not _list(host=host)

    @pytest.mark.asyncio
    async def test_enter_and_click_emit_the_same_exact_key(self) -> None:
        """Enter and a mouse click both emit ``SessionSelected`` with the unclipped key."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            await _mounted_panel(pilot=pilot, host=host, count=3)
            await pilot.press("down", "enter")
            await pilot.click(_row_widgets(host=host)[2])
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()

            assert host.selected == [
                _key(session_id="child-01"),
                _key(session_id="child-02"),
                _key(session_id="child-02"),
            ]

    @pytest.mark.asyncio
    async def test_twenty_rows_scroll_to_keep_selection_visible(self) -> None:
        """Twenty rows show five at a time and scroll as Down moves the selection."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            session_list: FleetSessionList = await _mounted_panel(pilot=pilot, host=host, count=20)
            assert session_list.outer_size.height == 5
            for _ in range(12):
                await pilot.press("down")
            await pilot.pause()

            assert session_list.index == 12
            assert session_list.scroll_y > 0
            highlighted: SubAgentFleetRow = _row_widgets(host=host)[12]
            assert session_list.region.contains_region(highlighted.region)

    @pytest.mark.asyncio
    async def test_key_click_and_wheel_advance_the_revision_natively(self) -> None:
        """Each local input kind advances the revision without breaking native behaviour."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            session_list: FleetSessionList = await _mounted_panel(pilot=pilot, host=host, count=20)
            start: int = session_list.navigation_revision
            await pilot.press("down")
            assert (session_list.navigation_revision, session_list.index) == (start + 1, 1)
            await pilot.click(_row_widgets(host=host)[3])
            await pilot.pause()
            assert session_list.navigation_revision > start + 1
            assert session_list.index == 3
            after_click: int = session_list.navigation_revision
            await _post_wheel(pilot=pilot, target=session_list, direction="down")
            assert session_list.navigation_revision == after_click + 1
            scrolled_y: float = session_list.scroll_y
            assert scrolled_y > 0
            await _post_wheel(pilot=pilot, target=session_list, direction="up")
            assert session_list.navigation_revision == after_click + 2
            assert session_list.scroll_y < scrolled_y


# ---------------------------------------------------------------------------
# Races — user navigation during a structural mount or before restoration
# ---------------------------------------------------------------------------


class _GatedExtend:
    """Hold ``FleetSessionList.extend`` after mounting until the test releases it.

    Models a structural refresh whose mount is still awaiting Textual when the
    user acts: the new rows exist, the index is not restored yet.
    """

    def __init__(self, *, session_list: FleetSessionList) -> None:
        """Wrap the list's native extend.

        Args:
            session_list (FleetSessionList): List whose extend is gated.
        """
        self._native_extend = session_list.extend
        self.mounted: asyncio.Event = asyncio.Event()
        self.release: asyncio.Event = asyncio.Event()

    async def __call__(self, items: list[SubAgentFleetRow]) -> None:
        """Mount natively, signal, then wait for release.

        Args:
            items (list[SubAgentFleetRow]): Rows to mount.
        """
        await self._native_extend(items)
        self.mounted.set()
        await self.release.wait()


async def _act(*, pilot: Pilot, host: _PanelHost, kind: str) -> None:
    """Perform one user input of ``kind`` on the populated list.

    Args:
        pilot (Pilot): Active pilot.
        host (_PanelHost): Running host.
        kind (str): ``key`` (Down), ``click`` (fourth visible row) or ``wheel`` (scroll down).
    """
    if kind == "key":
        await pilot.press("down")
        return
    if kind == "click":
        await pilot.pause()
        first_visible: int = int(_list(host=host).scroll_y)
        await pilot.click(_row_widgets(host=host)[first_visible + 3])
        await pilot.pause()
        return
    await _post_wheel(pilot=pilot, target=_list(host=host), direction="down")


class TestNavigationRaces:
    """The latest user navigation wins over a queued selection or scroll restoration."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("kind", "expected"), [("key", "child-new"), ("click", "child-02"), ("wheel", "child-01")]
    )
    async def test_input_during_structural_mount_wins(self, kind: str, expected: str) -> None:
        """Input while new rows mount keeps the user's latest row, not a stale one.

        Key and click move the highlight, so their row wins; a wheel only
        scrolls, so the previously selected key stays selected.
        """
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            session_list: FleetSessionList = await _mounted_panel(pilot=pilot, host=host, count=4)
            session_list.index = 1
            await pilot.pause()
            gate: _GatedExtend = _GatedExtend(session_list=session_list)
            with patch.object(session_list, "extend", new=gate):
                apply = asyncio.create_task(
                    host.panel.apply_snapshot(
                        snapshot=_snapshot(session_ids=["child-new", *_children(count=4)])
                    )
                )
                await gate.mounted.wait()
                await _act(pilot=pilot, host=host, kind=kind)
                gate.release.set()
                await apply
            await pilot.pause()

            assert _selected_session(host=host) == expected

    @pytest.mark.asyncio
    async def test_structural_mount_without_input_restores_old_key(self) -> None:
        """Control: the same gated mount with no input restores the previously selected key."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            session_list: FleetSessionList = await _mounted_panel(pilot=pilot, host=host, count=4)
            session_list.index = 1
            await pilot.pause()
            gate: _GatedExtend = _GatedExtend(session_list=session_list)
            with patch.object(session_list, "extend", new=gate):
                apply = asyncio.create_task(
                    host.panel.apply_snapshot(
                        snapshot=_snapshot(session_ids=["child-new", *_children(count=4)])
                    )
                )
                await gate.mounted.wait()
                gate.release.set()
                await apply
            await pilot.pause()

            assert _selected_session(host=host) == "child-01"

    @pytest.mark.asyncio
    async def test_wheel_offset_survives_structural_refresh_with_offscreen_highlight(self) -> None:
        """A wheel-scrolled list keeps its offset; the off-screen highlight does not pull it back."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            session_list: FleetSessionList = await _mounted_panel(pilot=pilot, host=host, count=20)
            assert session_list.index == 0
            for _ in range(4):
                await _post_wheel(pilot=pilot, target=session_list, direction="down")
            wheeled_y: float = session_list.scroll_y
            assert wheeled_y > session_list.outer_size.height

            await host.panel.apply_snapshot(snapshot=_snapshot(session_ids=_children(count=21)))
            await pilot.pause()
            await pilot.pause()

            assert (session_list.scroll_y, _selected_session(host=host)) == (wheeled_y, "child-00")

    @pytest.mark.asyncio
    async def test_visible_highlight_stays_visible_across_structural_refresh(self) -> None:
        """Control: a highlighted row on screen keeps the same offset and stays on screen."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            session_list: FleetSessionList = await _mounted_panel(pilot=pilot, host=host, count=20)
            for _ in range(8):
                await pilot.press("down")
            await pilot.pause()
            old_y: float = session_list.scroll_y
            assert old_y > 0

            await host.panel.apply_snapshot(snapshot=_snapshot(session_ids=_children(count=21)))
            await pilot.pause()
            await pilot.pause()

            highlighted: SubAgentFleetRow = _row_widgets(host=host)[8]
            assert (session_list.scroll_y, _selected_session(host=host)) == (old_y, "child-08")
            assert session_list.region.contains_region(highlighted.region)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["none", "key", "click", "wheel"])
    async def test_input_before_layout_restoration_cancels_it(self, kind: str) -> None:
        """Input after the rebuild but before the post-layout callback skips scroll restoration."""
        host: _PanelHost = _PanelHost()
        deferred: list[tuple[Callable[..., object], dict[str, object]]] = []

        async with host.run_test(size=(120, 30)) as pilot:
            session_list: FleetSessionList = await _mounted_panel(pilot=pilot, host=host, count=20)
            session_list.index = 10
            await pilot.pause()
            old_y: float = session_list.scroll_y
            assert old_y > 0
            native_after_refresh = session_list.call_after_refresh

            def _defer_panel_callbacks(
                callback: Callable[..., object], *args: object, **kwargs: object
            ) -> bool:
                """Hold the panel's restoration hops; pass native list callbacks through."""
                if getattr(callback, "__self__", None) is not host.panel:
                    return native_after_refresh(callback, *args, **kwargs)
                deferred.append((callback, kwargs))
                return True

            with patch.object(session_list, "call_after_refresh", new=_defer_panel_callbacks):
                await host.panel.apply_snapshot(snapshot=_snapshot(session_ids=_children(count=21)))
                await pilot.pause()
                session_list.scroll_to(y=0, animate=False, immediate=True)
                await pilot.pause()
                if kind != "none":
                    await _act(pilot=pilot, host=host, kind=kind)
                user_y: float = session_list.scroll_y
                while deferred:
                    callback, kwargs = deferred.pop(0)
                    callback(**kwargs)
            await pilot.pause()

            if kind == "none":
                assert session_list.scroll_y == old_y
                return
            assert session_list.scroll_y == user_y


# ---------------------------------------------------------------------------
# Reset — shielded application and no stale repaint
# ---------------------------------------------------------------------------


class TestReset:
    """``reset`` joins the in-flight application and always ends empty."""

    @pytest.mark.asyncio
    async def test_reset_waits_for_in_flight_apply_and_ends_empty(self) -> None:
        """A reset requested during a mount waits for it, then clears and hides the panel."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            session_list: FleetSessionList = await _mounted_panel(
                pilot=pilot, host=host, count=2, focus=False
            )
            gate: _GatedExtend = _GatedExtend(session_list=session_list)
            with patch.object(session_list, "extend", new=gate):
                apply = asyncio.create_task(
                    host.panel.apply_snapshot(snapshot=_snapshot(session_ids=_children(count=5)))
                )
                await gate.mounted.wait()
                reset = asyncio.create_task(host.panel.reset())
                await pilot.pause()
                assert not reset.done()
                gate.release.set()
                await asyncio.gather(apply, reset)
            await pilot.pause()

            assert _row_widgets(host=host) == []
            assert host.panel.display is False

    @pytest.mark.asyncio
    async def test_cancelled_caller_cannot_repaint_after_reset(self) -> None:
        """Cancelling an apply caller mid-mount finishes that apply before reset; nothing repaints later."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            session_list: FleetSessionList = await _mounted_panel(
                pilot=pilot, host=host, count=2, focus=False
            )
            gate: _GatedExtend = _GatedExtend(session_list=session_list)
            with patch.object(session_list, "extend", new=gate):
                stale = asyncio.create_task(
                    host.panel.apply_snapshot(snapshot=_snapshot(session_ids=_children(count=5)))
                )
                await gate.mounted.wait()
                stale.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await stale
                reset = asyncio.create_task(host.panel.reset())
                await pilot.pause()
                assert not reset.done()
                assert (
                    len(_row_widgets(host=host)) == 5
                ), "reset must not start before the shielded apply ends"
                gate.release.set()
                await reset
            await pilot.pause()
            await pilot.pause()

            assert _row_widgets(host=host) == []
            assert host.panel.display is False
            assert session_list.index is None


# ---------------------------------------------------------------------------
# Failed application — the next application and reset still work
# ---------------------------------------------------------------------------


class _PartiallyFailingExtend:
    """Mount only the first row, then raise once; later calls mount natively.

    Models a transient Textual mount failure that leaves the list partially
    populated, so the panel must not trust its own pre-mount bookkeeping.
    """

    def __init__(self, *, session_list: FleetSessionList) -> None:
        """Wrap the list's native extend.

        Args:
            session_list (FleetSessionList): List whose first extend fails.
        """
        self._native_extend = session_list.extend
        self.calls: int = 0

    async def __call__(self, items: list[SubAgentFleetRow]) -> None:
        """Fail the first call after a partial mount; delegate afterwards.

        Args:
            items (list[SubAgentFleetRow]): Rows to mount.

        Raises:
            RuntimeError: On the first call only, after mounting one row.
        """
        self.calls += 1
        if self.calls > 1:
            await self._native_extend(items)
            return
        await self._native_extend(items[:1])
        raise RuntimeError("mount failed once")


async def _fail_one_apply(*, pilot: Pilot, host: _PanelHost) -> None:
    """Run one structural application that fails partway through its mount.

    Requires ``_PartiallyFailingExtend`` installed on the list.

    Args:
        pilot (Pilot): Active pilot.
        host (_PanelHost): Running host.
    """
    with pytest.raises(RuntimeError, match="mount failed once"):
        await host.panel.apply_snapshot(snapshot=_snapshot(session_ids=_children(count=3)))
    await pilot.pause()


class TestFailedApplication:
    """One failed application reaches only its own caller and never wedges the panel."""

    @pytest.mark.asyncio
    async def test_later_apply_paints_new_rows_after_a_failed_apply(self) -> None:
        """After a partial mount failure, the next snapshot paints exactly its rows."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            session_list: FleetSessionList = await _mounted_panel(
                pilot=pilot, host=host, count=0, focus=False
            )
            extend: _PartiallyFailingExtend = _PartiallyFailingExtend(session_list=session_list)
            with patch.object(session_list, "extend", new=extend):
                await _fail_one_apply(pilot=pilot, host=host)
                await host.panel.apply_snapshot(snapshot=_snapshot(session_ids=["a", "b"]))
            await pilot.pause()

            assert [row.row.key.session_id for row in _row_widgets(host=host)] == ["a", "b"]
            assert host.panel.display is True

    @pytest.mark.asyncio
    async def test_retrying_the_failed_snapshot_mounts_every_row(self) -> None:
        """Bookkeeping follows the mounted rows, so a retry of the same keys rebuilds them."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            session_list: FleetSessionList = await _mounted_panel(
                pilot=pilot, host=host, count=0, focus=False
            )
            extend: _PartiallyFailingExtend = _PartiallyFailingExtend(session_list=session_list)
            with patch.object(session_list, "extend", new=extend):
                await _fail_one_apply(pilot=pilot, host=host)
                await host.panel.apply_snapshot(snapshot=_snapshot(session_ids=_children(count=3)))
            await pilot.pause()

            assert [row.row.key.session_id for row in _row_widgets(host=host)] == _children(count=3)

    @pytest.mark.asyncio
    async def test_reset_after_a_failed_apply_ends_empty_and_hidden(self) -> None:
        """Reset after a partial mount failure removes the stray row and hides the panel."""
        host: _PanelHost = _PanelHost()

        async with host.run_test(size=(120, 30)) as pilot:
            session_list: FleetSessionList = await _mounted_panel(
                pilot=pilot, host=host, count=0, focus=False
            )
            extend: _PartiallyFailingExtend = _PartiallyFailingExtend(session_list=session_list)
            with patch.object(session_list, "extend", new=extend):
                await _fail_one_apply(pilot=pilot, host=host)
                await host.panel.reset()
            await pilot.pause()

            assert _row_widgets(host=host) == []
            assert host.panel.display is False

    @pytest.mark.asyncio
    async def test_reset_joining_an_orphaned_failing_apply_still_ends_empty(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A cancelled caller's failing application is logged, never raised into the waiting reset."""
        host: _PanelHost = _PanelHost()
        failures: list[str] = []

        async with host.run_test(size=(120, 30)) as pilot:
            session_list: FleetSessionList = await _mounted_panel(
                pilot=pilot, host=host, count=2, focus=False
            )
            native_extend = session_list.extend
            gate: _GatedExtend = _GatedExtend(session_list=session_list)

            async def gated_then_failing(items: list[SubAgentFleetRow]) -> None:
                """Mount through the gate and fail once released; later mounts are native.

                Args:
                    items (list[SubAgentFleetRow]): Rows to mount.

                Raises:
                    RuntimeError: On the first call only, after the gate opens.
                """
                if failures:
                    await native_extend(items)
                    return
                failures.append("orphan")
                await gate(items)
                raise RuntimeError("mount failed after release")

            with patch.object(session_list, "extend", new=gated_then_failing):
                orphan = asyncio.create_task(
                    host.panel.apply_snapshot(snapshot=_snapshot(session_ids=_children(count=5)))
                )
                await gate.mounted.wait()
                orphan.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await orphan
                reset = asyncio.create_task(host.panel.reset())
                await pilot.pause()
                assert not reset.done()
                gate.release.set()
                await reset
            await pilot.pause()

            assert _row_widgets(host=host) == []
            assert host.panel.display is False
            assert "workflow_session_list_apply_failed" in caplog.messages


# ---------------------------------------------------------------------------
# Rendering cost and summary lines (spec 123, B7 and B11)
# ---------------------------------------------------------------------------


SUMMARY_COUNTS: SubAgentCountsDAO = SubAgentCountsDAO(running=6, queued=2, done=3, failed=1)
"""The spec's busy-path summary: six running, two queued, three done, one failed."""


class _LayoutRecordingScreen(Screen[None]):
    """Record every widget that asks this screen for a layout."""

    def __init__(self) -> None:
        """Start with no recorded layout requests."""
        super().__init__()
        self.layout_widgets: list[Widget] = []

    def post_message(self, message: Message) -> bool:
        """Record layout requests, then deliver every message unchanged.

        Args:
            message (Message): Message posted to the screen.

        Returns:
            bool: Whether the message was queued.
        """
        if isinstance(message, messages.Layout):
            self.layout_widgets.append(message.widget)
        return super().post_message(message)


class _RenderCostHost(_PanelHost):
    """Panel host that records style updates and layout requests inside the panel."""

    def __init__(self) -> None:
        """Start with no recorded style updates."""
        super().__init__()
        self.styled_nodes: list[DOMNode] = []

    def get_default_screen(self) -> Screen[None]:
        """Use the layout-recording screen as the default screen.

        Returns:
            Screen[None]: A new ``_LayoutRecordingScreen``.
        """
        return _LayoutRecordingScreen()

    # Keyword-only animate narrows Textual's signature; Textual always passes it by name (dom.py).
    def update_styles(self, node: DOMNode, *, animate: bool = True) -> None:  # type: ignore[override]
        """Record the restyled node, then restyle it natively.

        Args:
            node (DOMNode): Node whose classes or pseudo classes changed.
            animate (bool, optional): Native animation flag. Defaults to True.
        """
        self.styled_nodes.append(node)
        super().update_styles(node=node, animate=animate)

    def forget_recorded_work(self) -> None:
        """Clear what was recorded so far, before the step under test."""
        self.styled_nodes.clear()
        self.screen.layout_widgets.clear()

    def panel_style_updates(self) -> list[DOMNode]:
        """Return the recorded style updates of the panel and its descendants.

        Returns:
            list[DOMNode]: Restyled nodes inside the panel, in recording order.
        """
        return [node for node in self.styled_nodes if self.panel in node.ancestors_with_self]

    def panel_layouts(self) -> list[Widget]:
        """Return the recorded layout requests of the panel and its descendants.

        Returns:
            list[Widget]: Widgets inside the panel that asked for a layout, in recording order.
        """
        return [widget for widget in self.screen.layout_widgets if self.panel in widget.ancestors_with_self]


def _summary_row(
    *, orchestrator_session_id: str, counts: SubAgentCountsDAO, status: str = "running"
) -> WorkflowSessionRowDAO:
    """Build an orchestrator row as the projector paints it in the summary view.

    Args:
        orchestrator_session_id (str): Workflow's orchestrator session id.
        counts (SubAgentCountsDAO): The workflow's sub-agent totals.
        status (str, optional): Orchestrator display status. Defaults to ``"running"``.

    Returns:
        WorkflowSessionRowDAO: Frozen summary row.
    """
    return _row(
        session_id=orchestrator_session_id,
        orchestrator_session_id=orchestrator_session_id,
        sub_agent_counts=counts,
        status=status,
    )


async def _applied(*, pilot: Pilot, host: _RenderCostHost, rows: tuple[WorkflowSessionRowDAO, ...]) -> None:
    """Apply rows and let the resulting refresh settle.

    Args:
        pilot (Pilot): Active pilot.
        host (_RenderCostHost): Running host.
        rows (tuple[WorkflowSessionRowDAO, ...]): Rows to apply.
    """
    await host.panel.apply_snapshot(snapshot=WorkflowSessionSnapshotDAO(rows=rows))
    await pilot.pause()
    await pilot.pause()


class TestRenderingCost:
    """A refresh repaints only what changed (B11)."""

    @pytest.mark.asyncio
    async def test_identical_snapshot_causes_no_style_update_and_no_layout(self) -> None:
        """Re-applying equal rows restyles nothing and asks for no layout."""
        host: _RenderCostHost = _RenderCostHost()
        rows: tuple[WorkflowSessionRowDAO, ...] = (
            _row(session_id=ORCHESTRATOR_ID),
            _row(session_id="child-a", task_summary="Write the parser"),
            _row(session_id="child-b", task_summary="Write the tests", status="pending"),
            _row(session_id="child-c", task_summary="Update the docs", status="failed"),
        )

        async with host.run_test(size=(120, 30)) as pilot:
            await _applied(pilot=pilot, host=host, rows=rows)
            mounted: list[SubAgentFleetRow] = _row_widgets(host=host)
            host.forget_recorded_work()

            await _applied(pilot=pilot, host=host, rows=tuple(row.model_copy() for row in rows))

            assert _row_widgets(host=host) == mounted
            assert host.panel_style_updates() == []
            assert host.panel_layouts() == []

    @pytest.mark.asyncio
    async def test_status_change_repaints_glyph_word_and_colour_without_layout(self) -> None:
        """A running child that completes shows the completed glyph, word and colour, with no layout."""
        host: _RenderCostHost = _RenderCostHost()

        async with host.run_test(size=(120, 30)) as pilot:
            await _applied(pilot=pilot, host=host, rows=(_row(session_id="child-a", task_summary="Audit"),))
            host.forget_recorded_work()

            await _applied(
                pilot=pilot,
                host=host,
                rows=(_row(session_id="child-a", task_summary="Audit", status="completed"),),
            )

            row: SubAgentFleetRow = _row_widgets(host=host)[0]
            assert _painted(app=host, widget=row) == "▌● completed  child-a: Audit"
            assert _same_color(actual=row._status_glyph.styles.color.hex, expected=SLO_DEFAULT_THEME.success)
            assert _same_color(actual=row._status_word.styles.color.hex, expected=SLO_DEFAULT_THEME.success)
            assert host.panel_style_updates() == [row]
            assert host.panel_layouts() == []

    @pytest.mark.asyncio
    async def test_changed_count_repaints_the_summary_label_without_layout(self) -> None:
        """A summary line whose counts change repaints its label in place, with no layout."""
        host: _RenderCostHost = _RenderCostHost()

        async with host.run_test(size=(160, 30)) as pilot:
            await _applied(
                pilot=pilot,
                host=host,
                rows=(_summary_row(orchestrator_session_id=ORCHESTRATOR_ID, counts=SUMMARY_COUNTS),),
            )
            row: SubAgentFleetRow = _row_widgets(host=host)[0]
            host.forget_recorded_work()

            await _applied(
                pilot=pilot,
                host=host,
                rows=(
                    _summary_row(
                        orchestrator_session_id=ORCHESTRATOR_ID,
                        counts=SUMMARY_COUNTS.model_copy(update={"running": 5, "done": 4}),
                    ),
                ),
            )

            assert _row_widgets(host=host) == [row]
            assert _painted(app=host, widget=row) == (
                "▌◍ running    orch-1:  5 sub-agents running · 2 queued · 4 done · 1 failed · Enter: open visualizer"
            )
            assert host.panel_style_updates() == []
            assert host.panel_layouts() == []


class TestSummaryLine:
    """A summary line names one workflow and opens its visualizer (B5, B7)."""

    @pytest.mark.asyncio
    async def test_enter_and_click_on_a_summary_line_request_the_visualizer(self) -> None:
        """Enter and click on summary lines post VisualizerRequested for that orchestrator only."""
        host: _RenderCostHost = _RenderCostHost()
        rows: tuple[WorkflowSessionRowDAO, ...] = (
            _summary_row(orchestrator_session_id="orch-41", counts=SUMMARY_COUNTS),
            _summary_row(orchestrator_session_id="orch-57", counts=SubAgentCountsDAO(running=1)),
        )

        async with host.run_test(size=(120, 30)) as pilot:
            await _applied(pilot=pilot, host=host, rows=rows)
            host.panel.focus_sessions()
            await pilot.pause()
            await pilot.press("enter")
            await pilot.click(_row_widgets(host=host)[1])
            await pilot.pause()

            assert host.visualizer_requests == ["orch-41", "orch-57"]
            assert host.selected == []

    @pytest.mark.asyncio
    async def test_ordinary_row_next_to_a_summary_line_still_selects_its_session(self) -> None:
        """An ordinary row keeps posting SessionSelected with its exact key."""
        host: _RenderCostHost = _RenderCostHost()
        ordinary: WorkflowSessionRowDAO = _row(session_id="child-a", task_summary="Audit")
        rows: tuple[WorkflowSessionRowDAO, ...] = (
            _summary_row(orchestrator_session_id="orch-41", counts=SUMMARY_COUNTS),
            ordinary,
        )

        async with host.run_test(size=(120, 30)) as pilot:
            await _applied(pilot=pilot, host=host, rows=rows)
            host.panel.focus_sessions()
            await pilot.pause()
            await pilot.press("down", "enter")
            await pilot.click(_row_widgets(host=host)[1])
            await pilot.pause()

            assert host.selected == [ordinary.key, ordinary.key]
            assert host.visualizer_requests == []

    @pytest.mark.asyncio
    async def test_summary_lines_name_their_workflow_and_counts_at_80_columns(self) -> None:
        """At 80 columns, UUID workflows with equal counts keep status, a distinct id and the counts."""
        summaries: list[SubAgentFleetRow] = [
            SubAgentFleetRow(
                row=_summary_row(
                    orchestrator_session_id=orchestrator_session_id, counts=SUMMARY_COUNTS, status=status
                )
            )
            for orchestrator_session_id, status in (
                ("3f2a9c4e-8b1d-4c6a-9e2f-7a5b3c1d0e9f", "running"),
                ("b71d0c58-2f4e-4a39-8c60-1e9d7f3a2b45", "stalled"),
            )
        ]

        async with _RowHost(rows=summaries).run_test(size=(80, 10)) as pilot:
            await pilot.pause()

            painted: list[str] = [_painted(app=pilot.app, widget=summary) for summary in summaries]
            counts: str = "6 sub-agents running · 2 queued · 3 done · 1 failed"
            assert painted[0].startswith(f"◍ running    3f2a9c4e-8… {counts}")
            assert painted[1].startswith(f"· stalled    b71d0c58-2… {counts}")


# ---------------------------------------------------------------------------
# Retained batch summary lines (spec 123 audit D4)
# ---------------------------------------------------------------------------


CURRENT_DISPATCH: str = "5d6e7f80-9a1b-4c2d-8e3f-405162738495"
"""Attached batch the parent runs now."""

RETAINED_DISPATCH: str = "0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d"
"""Older attached batch of the same parent, restored after a newer batch replaced it."""


def _batch_summary_row(*, attached_dispatch_id: str, retained_batch: bool) -> WorkflowSessionRowDAO:
    """Build the summary line of one attached batch of ``ORCHESTRATOR_ID``.

    Args:
        attached_dispatch_id (str): The batch's dispatch UUID, part of the composite key.
        retained_batch (bool): Whether the batch is an older, retained one.

    Returns:
        WorkflowSessionRowDAO: Frozen summary-view orchestrator row.
    """
    return WorkflowSessionRowDAO(
        key=WorkflowSessionKeyDAO(
            orchestrator_session_id=ORCHESTRATOR_ID,
            session_id=ORCHESTRATOR_ID,
            attached_dispatch_id=attached_dispatch_id,
        ),
        role="orchestrator",
        status="running",
        dispatch_id=attached_dispatch_id,
        task_text="",
        task_text_complete=False,
        retained_batch=retained_batch,
        sub_agent_counts=SUMMARY_COUNTS,
    )


class TestRetainedBatchSummaryLine:
    """A retained batch's summary line says so and opens that batch's progress view."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(argnames="columns", argvalues=[80, 120])
    async def test_retained_and_current_batches_paint_differently(self, columns: int) -> None:
        """The retained line starts its label with ``[retained batch]``; the current one does not."""
        current_line: SubAgentFleetRow = SubAgentFleetRow(
            row=_batch_summary_row(attached_dispatch_id=CURRENT_DISPATCH, retained_batch=False)
        )
        retained_line: SubAgentFleetRow = SubAgentFleetRow(
            row=_batch_summary_row(attached_dispatch_id=RETAINED_DISPATCH, retained_batch=True)
        )
        identity: str = "◍ running    orch-1:  "
        counts: str = "6 sub-agents running · 2 queued · 3 done · 1 failed"

        async with _RowHost(rows=[current_line, retained_line]).run_test(size=(columns, 10)) as pilot:
            await pilot.pause()

            painted_current: str = _painted(app=pilot.app, widget=current_line)
            painted_retained: str = _painted(app=pilot.app, widget=retained_line)
            assert painted_current.startswith(f"{identity}6 sub-agents running")
            assert painted_retained.startswith(f"{identity}[retained batch] 6 sub-agents running")
            if columns == 120:
                assert painted_current == f"{identity}{counts} · Enter: open visualizer"
                assert painted_retained == f"{identity}[retained batch] {counts} · Enter: open progress"

    @pytest.mark.asyncio
    async def test_retained_line_selects_its_exact_batch_and_current_line_requests_the_visualizer(
        self,
    ) -> None:
        """Enter and click on the retained line post its composite key; the current line still visualizes."""
        host: _RenderCostHost = _RenderCostHost()
        current: WorkflowSessionRowDAO = _batch_summary_row(
            attached_dispatch_id=CURRENT_DISPATCH, retained_batch=False
        )
        retained: WorkflowSessionRowDAO = _batch_summary_row(
            attached_dispatch_id=RETAINED_DISPATCH, retained_batch=True
        )

        async with host.run_test(size=(120, 30)) as pilot:
            await _applied(pilot=pilot, host=host, rows=(current, retained))
            host.panel.focus_sessions()
            await pilot.pause()
            await pilot.press("down", "enter")
            await pilot.click(_row_widgets(host=host)[1])
            await pilot.pause()

            assert host.selected == [retained.key, retained.key]
            assert host.selected[0].attached_dispatch_id == RETAINED_DISPATCH
            assert host.visualizer_requests == []

            await pilot.click(_row_widgets(host=host)[0])
            await pilot.pause()

            assert host.visualizer_requests == [ORCHESTRATOR_ID]
            assert host.selected == [retained.key, retained.key]
