"""Deterministic Docs reading with independent authoritative UTF-16 anchors."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Optional, Literal, cast
from src.connectors.adapters.google_drive_docs.dao import (
    ExtractedGoogleDocContentDAO,
    GoogleDocStructuralBlockDAO,
    GoogleDocTabSummaryDAO,
)
from src.connectors.errors import ConnectorConfigError


class GoogleDocsContentExtractor:
    """Read a selected tab without treating rendered text as editable coordinates."""

    @classmethod
    def extract(
        cls,
        *,
        document_json: Mapping[str, object],
        tab_id: Optional[str] = None,
        max_chars: int = 32000,
        max_structural_blocks: int = 200,
    ) -> ExtractedGoogleDocContentDAO:
        """Return tab metadata, live anchors and bounded human-readable content.

        Args:
            document_json: Bounded decoded Docs response.
            tab_id: Requested tab; defaults to the first tab, or legacy body.
            max_chars: Rendered character cap.
            max_structural_blocks: Maximum returned coordinate anchors.
        Returns:
            Selected-tab content with independent UTF-16 coordinates.
        Raises:
            ConnectorConfigError: Tab is absent or provider structures are malformed.
        """
        tabs: list[GoogleDocTabSummaryDAO] = []
        bodies: dict[str, Mapping[str, object]] = {}
        cls._collect_tabs(
            tabs_json=document_json.get("tabs", []), parent_tab_id=None, tabs=tabs, bodies=bodies
        )
        active: Optional[GoogleDocTabSummaryDAO] = (
            next((tab for tab in tabs if tab.tab_id == tab_id), None)
            if tab_id is not None
            else (tabs[0] if tabs else None)
        )
        if tab_id is not None and active is None:
            raise ConnectorConfigError("tab_not_found")
        body = (
            bodies[active.tab_id]
            if active
            else cls._mapping({} if "tabs" in document_json else document_json.get("body", {}))
        )
        elements = cls._sequence(body.get("content", []))
        omitted: set[str] = set()
        rendered: str = cls._render_elements(elements=elements, omitted=omitted)
        blocks: list[GoogleDocStructuralBlockDAO] = []
        for element in elements[:max_structural_blocks]:
            structural = cls._mapping(element)
            kind = next(
                (
                    key
                    for key in ("paragraph", "table", "sectionBreak", "tableOfContents")
                    if key in structural
                ),
                "other",
            )
            blocks.append(
                GoogleDocStructuralBlockDAO(
                    block_kind=cast(
                        Literal["paragraph", "table", "section_break", "table_of_contents", "other"],
                        {"sectionBreak": "section_break", "tableOfContents": "table_of_contents"}.get(
                            kind, kind
                        ),
                    ),
                    start_index=cls._index(structural.get("startIndex", 0)),
                    end_index=cls._index(structural.get("endIndex", 1)),
                    tab_id=active.tab_id if active else None,
                    text_preview=cls._render_elements(elements=[structural], omitted=set())[:160],
                )
            )
        return ExtractedGoogleDocContentDAO(
            tabs=tuple(tabs),
            active_tab_id=active.tab_id if active else None,
            active_tab_title=active.title if active else None,
            body_end_index=cls._index(cls._mapping(elements[-1]).get("endIndex", 1)) if elements else 1,
            has_pending_suggestions=cls._has_suggestions(value=body),
            structural_blocks=tuple(blocks),
            structural_blocks_truncated=len(elements) > max_structural_blocks,
            content=rendered[:max_chars],
            truncated=len(rendered) > max_chars,
            total_chars=len(rendered),
            omitted_element_types=tuple(sorted(omitted)),
        )

    @staticmethod
    def _mapping(value: object) -> Mapping[str, object]:
        """Narrow a provider JSON object without silently coercing malformed structures."""
        if not isinstance(value, dict):
            raise ConnectorConfigError("malformed_document")
        return value

    @staticmethod
    def _sequence(value: object) -> list[object]:
        """Require a provider JSON array."""
        if not isinstance(value, list):
            raise ConnectorConfigError("malformed_document")
        return value

    @staticmethod
    def _index(value: object) -> int:
        """Require an actual integer coordinate, not a Boolean."""
        if type(value) is not int:
            raise ConnectorConfigError("malformed_document")
        return cast(int, value)

    @classmethod
    def _collect_tabs(
        cls,
        *,
        tabs_json: object,
        parent_tab_id: Optional[str],
        tabs: list[GoogleDocTabSummaryDAO],
        bodies: dict[str, Mapping[str, object]],
    ) -> None:
        """Flatten nested tabs depth-first while retaining their owning bodies."""
        for value in cls._sequence(tabs_json):
            tab = cls._mapping(value)
            properties = cls._mapping(tab.get("tabProperties", {}))
            summary = GoogleDocTabSummaryDAO(
                tab_id=cast(str, properties.get("tabId")),
                title=cast(str, properties.get("title", "")),
                index=cls._index(properties.get("index", 0)),
                parent_tab_id=parent_tab_id,
            )
            tabs.append(summary)
            bodies[summary.tab_id] = cls._mapping(cls._mapping(tab.get("documentTab", {})).get("body", {}))
            cls._collect_tabs(
                tabs_json=tab.get("childTabs", []), parent_tab_id=summary.tab_id, tabs=tabs, bodies=bodies
            )

    @classmethod
    def _has_suggestions(cls, *, value: object) -> bool:
        """Find pending insertion/deletion IDs anywhere in the selected body."""
        if isinstance(value, dict):
            return any(
                (
                    bool(item)
                    if key in ("suggestedInsertionIds", "suggestedDeletionIds")
                    else cls._has_suggestions(value=item)
                )
                for key, item in value.items()
            )
        if isinstance(value, list):
            return any(cls._has_suggestions(value=item) for item in value)
        return False

    @classmethod
    def _render_elements(cls, *, elements: list[object], omitted: set[str]) -> str:
        """Render paragraphs and tables, recording unsupported structural elements."""
        pieces: list[str] = []
        for value in elements:
            element = cls._mapping(value)
            if "paragraph" in element:
                pieces.append(
                    cls._render_paragraph(paragraph=cls._mapping(element["paragraph"]), omitted=omitted)
                )
            elif "table" in element:
                pieces.append(cls._render_table(table=cls._mapping(element["table"]), omitted=omitted))
            else:
                omitted.update(key for key in element if key not in ("startIndex", "endIndex"))
        return "".join(pieces)

    @classmethod
    def _render_paragraph(cls, *, paragraph: Mapping[str, object], omitted: set[str]) -> str:
        """Exclude suggested insertions but keep live anchors unchanged."""
        pieces: list[str] = []
        for value in cls._sequence(paragraph.get("elements", [])):
            element = cls._mapping(value)
            if element.get("suggestedInsertionIds"):
                continue
            if "textRun" in element:
                text_run = cls._mapping(element["textRun"])
                if not text_run.get("suggestedInsertionIds"):
                    pieces.append(str(text_run.get("content", "")))
            else:
                omitted.update(
                    key for key in element if key not in ("startIndex", "endIndex", "suggestedDeletionIds")
                )
        if paragraph.get("positionedObjectIds"):
            omitted.add("positionedObject")
        style = cls._mapping(paragraph.get("paragraphStyle", {})).get("namedStyleType", "")
        prefix = ""
        if isinstance(style, str) and style in {f"HEADING_{level}" for level in range(1, 7)}:
            prefix = "#" * int(style[-1]) + " "
        if "bullet" in paragraph:
            prefix += "- "
        return prefix + "".join(pieces)

    @classmethod
    def _render_table(cls, *, table: Mapping[str, object], omitted: set[str]) -> str:
        """Render table cells recursively with readable row delimiters."""
        rows: list[str] = []
        for value in cls._sequence(table.get("tableRows", [])):
            row = cls._mapping(value)
            cells = [
                cls._render_elements(
                    elements=cls._sequence(cls._mapping(cell).get("content", [])), omitted=omitted
                ).rstrip("\n")
                for cell in cls._sequence(row.get("tableCells", []))
            ]
            rows.append(" | ".join(cells) + "\n")
        return "".join(rows)
