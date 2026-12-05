"""Unit tests for the tool file change the helper exposes for diffs (114 §4.5, slice 114.a.2).

``ToolFileChangeDAO.from_tool_call`` is a pure projection of a stored tool input, and
``ToolFileChangeBudget`` a pure rule over one page of views, so these tests build stored
events directly; the journey through the real helper is in
``test_desktop_helper_read_journey.py::TestToolFileChange``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional
from uuid import uuid4

from src.agents.slo_agent.history.dao import (
    HistoryEventKind,
    SessionHistoryEventDAO,
    SessionHistoryEventPayloadDAO,
)
from src.desktop.history.dao import (
    TOOL_FILE_CHANGE_MAX_BYTES,
    TOOL_FILE_CHANGES_PER_PAGE_MAX_BYTES,
    EditPairDAO,
    HistoryEventViewDAO,
    ToolFileChangeBudget,
    ToolFileChangeDAO,
)

_SESSION_ID: str = str(uuid4())
_LONG_OLD_TEXT: str = "const before = 1\n" * 200
"""3,400 characters: longer than the 2,000-character input preview, so the change is not a cut preview."""
_LONG_NEW_TEXT: str = "const after = 2\n" * 200


def _tool_file_change(
    *, tool_name: Optional[str], tool_input: Optional[dict[str, Any]]
) -> Optional[ToolFileChangeDAO]:
    """Project one tool call for the test session.

    Args:
        tool_name (Optional[str]): Stored tool name.
        tool_input (Optional[dict[str, Any]]): Stored tool input.

    Returns:
        Optional[ToolFileChangeDAO]: The change, or None.
    """
    return ToolFileChangeDAO.from_tool_call(
        tool_name=tool_name, tool_input=tool_input, session_id=_SESSION_ID
    )


def _stored_event(
    *, kind: HistoryEventKind, payload: SessionHistoryEventPayloadDAO, sequence: int = 1
) -> SessionHistoryEventDAO:
    """Build one event as the store decodes it from ``events.jsonl``.

    Args:
        kind (HistoryEventKind): Event kind.
        payload (SessionHistoryEventPayloadDAO): Event payload.
        sequence (int): Store-assigned sequence.

    Returns:
        SessionHistoryEventDAO: The stored event.
    """
    return SessionHistoryEventDAO(
        session_id=_SESSION_ID,
        turn_id="turn-1",
        sequence=sequence,
        kind=kind,
        recorded_at=datetime.now(tz=timezone.utc),
        payload=payload,
    )


def _edit_view(*, sequence: int, text_bytes: int) -> HistoryEventViewDAO:
    """Build the view of an ``edit`` call whose old and new texts together hold ``text_bytes`` ASCII bytes.

    Args:
        sequence (int): Store-assigned sequence.
        text_bytes (int): UTF-8 size of old plus new text.

    Returns:
        HistoryEventViewDAO: A view that carries its tool file change.
    """
    half: int = text_bytes // 2
    event: SessionHistoryEventDAO = _stored_event(
        kind="tool_call",
        sequence=sequence,
        payload=SessionHistoryEventPayloadDAO(
            tool_name="edit",
            tool_call_id=f"call-{sequence}",
            tool_input={"path": "f.txt", "edits": [{"oldText": "a" * half, "newText": "b" * half}]},
        ),
    )
    view: Optional[HistoryEventViewDAO] = HistoryEventViewDAO.from_event(event=event)
    assert view is not None
    return view


class TestEditChanges:
    """An ``edit`` call becomes its exact pairs, named the way the wire names them."""

    def test_edit_with_two_pairs_keeps_each_pair_whole_when_texts_are_longer_than_the_preview(self) -> None:
        change: Optional[ToolFileChangeDAO] = _tool_file_change(
            tool_name="edit",
            tool_input={
                "path": "src/auth/session.ts",
                "edits": [
                    {"oldText": _LONG_OLD_TEXT, "newText": _LONG_NEW_TEXT},
                    {"oldText": "return a", "newText": "return b", "note": "ignored"},
                ],
            },
        )

        assert change == ToolFileChangeDAO(
            operation="edit",
            path="src/auth/session.ts",
            edits=[
                EditPairDAO(old_text=_LONG_OLD_TEXT, new_text=_LONG_NEW_TEXT),
                EditPairDAO(old_text="return a", new_text="return b"),
            ],
            content=None,
        )

    def test_store_field_names_become_snake_case_wire_names(self) -> None:
        change: Optional[ToolFileChangeDAO] = _tool_file_change(
            tool_name="edit", tool_input={"path": "a.py", "edits": [{"oldText": "x", "newText": "y"}]}
        )

        assert change is not None
        assert change.model_dump(mode="json") == {
            "operation": "edit",
            "path": "a.py",
            "edits": [{"old_text": "x", "new_text": "y"}],
            "content": None,
        }

    def test_unicode_and_newlines_are_kept_exactly(self) -> None:
        old_text: str = "naïve = '🙂'\r\n\tindent\n"
        new_text: str = "naïve = '😀'\n​\n"

        change: Optional[ToolFileChangeDAO] = _tool_file_change(
            tool_name="edit",
            tool_input={"path": "ü/ñ.py", "edits": [{"oldText": old_text, "newText": new_text}]},
        )

        assert change is not None
        assert change.path == "ü/ñ.py"
        assert change.edits == [EditPairDAO(old_text=old_text, new_text=new_text)]


class TestWriteChanges:
    """A ``write`` call becomes its whole content."""

    def test_write_keeps_its_content(self) -> None:
        change: Optional[ToolFileChangeDAO] = _tool_file_change(
            tool_name="write", tool_input={"path": "notes/plan.md", "content": "# Plan\n\n- one\n"}
        )

        assert change == ToolFileChangeDAO(
            operation="write", path="notes/plan.md", edits=[], content="# Plan\n\n- one\n"
        )

    def test_write_of_an_empty_file_keeps_the_empty_content(self) -> None:
        change: Optional[ToolFileChangeDAO] = _tool_file_change(
            tool_name="write", tool_input={"path": "empty.txt", "content": ""}
        )

        assert change is not None
        assert change.content == ""


class TestNoChange:
    """Every input that is not a well-formed edit or write gives no change, and never raises."""

    def test_other_tool_has_no_change(self) -> None:
        assert _tool_file_change(tool_name="read", tool_input={"path": "a.py"}) is None

    def test_missing_tool_name_or_input_has_no_change(self) -> None:
        assert _tool_file_change(tool_name=None, tool_input={"path": "a.py", "content": "x"}) is None
        assert _tool_file_change(tool_name="write", tool_input=None) is None

    def test_missing_path_has_no_change(self) -> None:
        assert _tool_file_change(tool_name="write", tool_input={"content": "x"}) is None

    def test_empty_path_has_no_change(self) -> None:
        assert _tool_file_change(tool_name="write", tool_input={"path": "", "content": "x"}) is None

    def test_edits_that_are_not_a_list_have_no_change(self) -> None:
        assert _tool_file_change(tool_name="edit", tool_input={"path": "a.py", "edits": "oldText"}) is None

    def test_empty_edits_have_no_change(self) -> None:
        assert _tool_file_change(tool_name="edit", tool_input={"path": "a.py", "edits": []}) is None

    def test_edit_pair_without_new_text_has_no_change(self) -> None:
        assert (
            _tool_file_change(tool_name="edit", tool_input={"path": "a.py", "edits": [{"oldText": "x"}]})
            is None
        )

    def test_non_string_content_is_not_coerced(self) -> None:
        assert _tool_file_change(tool_name="write", tool_input={"path": "a.py", "content": 42}) is None


class TestSizeCap:
    """The cap counts UTF-8 bytes of path and every text, so a character cap cannot be passed on the wire."""

    def test_change_at_the_cap_is_kept(self) -> None:
        path: str = "a.txt"
        content: str = "x" * (TOOL_FILE_CHANGE_MAX_BYTES - len(path))

        change: Optional[ToolFileChangeDAO] = _tool_file_change(
            tool_name="write", tool_input={"path": path, "content": content}
        )

        assert change is not None
        assert change.byte_size == TOOL_FILE_CHANGE_MAX_BYTES

    def test_change_over_the_cap_has_no_change(self) -> None:
        content: str = "x" * TOOL_FILE_CHANGE_MAX_BYTES

        assert _tool_file_change(tool_name="write", tool_input={"path": "a.txt", "content": content}) is None

    def test_four_byte_characters_under_a_character_cap_but_over_the_byte_cap_have_no_change(self) -> None:
        content: str = "😀" * 40_000

        assert len(content) < TOOL_FILE_CHANGE_MAX_BYTES
        assert _tool_file_change(tool_name="write", tool_input={"path": "a.txt", "content": content}) is None

    def test_edit_pairs_count_old_and_new_text(self) -> None:
        half: int = TOOL_FILE_CHANGE_MAX_BYTES // 2
        edits: list[dict[str, str]] = [{"oldText": "o" * half, "newText": "n" * half}]

        assert _tool_file_change(tool_name="edit", tool_input={"path": "a.txt", "edits": edits}) is None


class TestHistoryEventView:
    """``from_event`` sets the change only on ``tool_call`` events and keeps the preview unchanged."""

    def test_tool_call_carries_the_change_and_the_unchanged_preview(self) -> None:
        tool_input: dict[str, Any] = {
            "path": "a.ts",
            "edits": [{"oldText": _LONG_OLD_TEXT, "newText": _LONG_NEW_TEXT}],
        }
        event: SessionHistoryEventDAO = _stored_event(
            kind="tool_call",
            payload=SessionHistoryEventPayloadDAO(
                tool_name="edit", tool_call_id="call-1", tool_input=tool_input
            ),
        )

        view: Optional[HistoryEventViewDAO] = HistoryEventViewDAO.from_event(event=event)

        assert view is not None
        assert view.tool_file_change is not None
        assert view.tool_file_change.edits[0].old_text == _LONG_OLD_TEXT
        assert view.tool_input_preview is not None
        assert len(view.tool_input_preview) == 2_000

    def test_tool_result_of_an_edit_has_no_change(self) -> None:
        event: SessionHistoryEventDAO = _stored_event(
            kind="tool_result",
            payload=SessionHistoryEventPayloadDAO(
                tool_name="edit",
                tool_call_id="call-1",
                tool_input={"path": "a.ts", "content": "x"},
                tool_output="Applied 1 edit(s) to a.ts",
            ),
        )

        view: Optional[HistoryEventViewDAO] = HistoryEventViewDAO.from_event(event=event)

        assert view is not None
        assert view.tool_file_change is None

    def test_older_tool_call_without_input_has_no_change(self) -> None:
        event: SessionHistoryEventDAO = _stored_event(
            kind="tool_call", payload=SessionHistoryEventPayloadDAO(tool_name="write", tool_call_id="call-1")
        )

        view: Optional[HistoryEventViewDAO] = HistoryEventViewDAO.from_event(event=event)

        assert view is not None
        assert view.tool_file_change is None


class TestPageBudget:
    """Changes are kept in page order until the page budget is spent; later ones lose only their change."""

    def test_changes_beyond_the_page_budget_are_sent_without_their_change(self) -> None:
        change_bytes: int = 120_000
        views: list[HistoryEventViewDAO] = [
            _edit_view(sequence=sequence, text_bytes=change_bytes) for sequence in range(1, 6)
        ]

        budgeted: list[HistoryEventViewDAO] = ToolFileChangeBudget.omit_changes_over_budget(
            views=views, session_id=_SESSION_ID
        )

        kept: list[bool] = [view.tool_file_change is not None for view in budgeted]
        assert kept == [True, True, True, False, False]
        assert 3 * change_bytes <= TOOL_FILE_CHANGES_PER_PAGE_MAX_BYTES < 4 * change_bytes
        assert [view.tool_input_preview for view in budgeted] == [view.tool_input_preview for view in views]
        assert [view.sequence for view in budgeted] == [1, 2, 3, 4, 5]

    def test_a_smaller_later_change_still_fits_after_a_change_that_did_not(self) -> None:
        views: list[HistoryEventViewDAO] = [
            _edit_view(sequence=1, text_bytes=120_000),
            _edit_view(sequence=2, text_bytes=120_000),
            _edit_view(sequence=3, text_bytes=120_000),
            _edit_view(sequence=4, text_bytes=120_000),
            _edit_view(sequence=5, text_bytes=10_000),
        ]

        budgeted: list[HistoryEventViewDAO] = ToolFileChangeBudget.omit_changes_over_budget(
            views=views, session_id=_SESSION_ID
        )

        assert [view.tool_file_change is not None for view in budgeted] == [True, True, True, False, True]
