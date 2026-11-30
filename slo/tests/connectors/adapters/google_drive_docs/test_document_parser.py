"""Pure Docs coordinate and readable-text contracts."""

from __future__ import annotations

import pytest
from src.connectors.errors import ConnectorConfigError


def test_extract_tabs_tables_utf16_structural_blocks_suggestions_and_truncation() -> None:
    """Keep live indices independent of rendered headings, emoji and suggestions."""
    from src.connectors.adapters.google_drive_docs.document_parser import GoogleDocsContentExtractor

    paragraph = {
        "startIndex": 1,
        "endIndex": 12,
        "paragraph": {
            "paragraphStyle": {"namedStyleType": "HEADING_2"},
            "elements": [
                {"textRun": {"content": "Hi😀\n"}},
                {"suggestedInsertionIds": ["s"], "textRun": {"content": "hidden"}},
                {"inlineObjectElement": {"inlineObjectId": "image"}},
            ],
        },
    }
    document = {
        "tabs": [
            {
                "tabProperties": {"tabId": "t.0", "title": "First", "index": 0},
                "documentTab": {
                    "body": {"content": [paragraph, {"startIndex": 12, "endIndex": 14, "sectionBreak": {}}]}
                },
                "childTabs": [
                    {
                        "tabProperties": {"tabId": "t.1", "title": "Child", "index": 1},
                        "documentTab": {"body": {"content": []}},
                    }
                ],
            }
        ]
    }
    result = GoogleDocsContentExtractor.extract(document_json=document, max_chars=5, max_structural_blocks=1)
    assert result.content == "## Hi"
    assert result.total_chars == len("## Hi😀\n")
    assert result.truncated and result.has_pending_suggestions and result.structural_blocks_truncated
    assert result.body_end_index == 14
    assert result.structural_blocks[0].start_index == 1
    assert result.structural_blocks[0].end_index == 12
    assert result.structural_blocks[0].tab_id == "t.0"
    assert result.tabs[1].parent_tab_id == "t.0"
    assert set(result.omitted_element_types) == {"inlineObjectElement", "sectionBreak"}
    assert GoogleDocsContentExtractor.extract(document_json=document, tab_id="t.1").body_end_index == 1
    with pytest.raises(ConnectorConfigError, match="tab_not_found"):
        GoogleDocsContentExtractor.extract(document_json=document, tab_id="absent")


def test_edit_guards_reject_unsafe_tab_scope_and_ids() -> None:
    """Reject ambiguous replacements and unsafe all-tab mixed operations before HTTP."""
    from pydantic import ValidationError
    from src.connectors.adapters.google_drive_docs.dao import GoogleDocsEditRequestDAO

    for arguments in (
        {"operations": [{"op": "replace_all_text", "find_text": "a", "replace_text": "b"}]},
        {"replace_all_tabs": True, "operations": [{"op": "append_text", "text": "a"}]},
        {
            "tab_id": "t.0",
            "replace_all_tabs": True,
            "operations": [{"op": "replace_all_text", "find_text": "a", "replace_text": "b"}],
        },
    ):
        with pytest.raises(ValidationError):
            GoogleDocsEditRequestDAO.model_validate(
                {"document_id": "doc_1234567890", "expected_revision_id": "r1", **arguments}
            )


def test_present_empty_tabs_never_falls_back_to_legacy_body() -> None:
    """Legacy body is admissible only when the tabs key is absent."""
    from src.connectors.adapters.google_drive_docs.document_parser import GoogleDocsContentExtractor

    document = {
        "tabs": [],
        "body": {
            "content": [
                {
                    "startIndex": 1,
                    "endIndex": 8,
                    "paragraph": {"elements": [{"textRun": {"content": "legacy"}}]},
                }
            ]
        },
    }
    assert GoogleDocsContentExtractor.extract(document_json=document).content == ""
