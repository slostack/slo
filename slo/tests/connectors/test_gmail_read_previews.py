"""Read preparation remains network-free and uses the specified operator labels."""

from __future__ import annotations

import pytest

from src.connectors.adapters.gmail.adapter import GmailConnectorAdapter
from tests.connectors.test_google_auth import build_google_context


@pytest.mark.parametrize(
    "action_id,arguments,headline",
    [
        ("gmail_search_messages", {"query": "in:inbox"}, "Search Gmail messages"),
        ("gmail_get_message", {"message_id": "message"}, "Read Gmail message"),
        ("gmail_get_thread", {"thread_id": "thread"}, "Read Gmail thread"),
    ],
)
async def test_read_preparation_has_specified_operator_headline(
    *, action_id: str, arguments: dict[str, object], headline: str
) -> None:
    """Prepare valid reads with no HTTP server and inspect the full target preview."""
    adapter = GmailConnectorAdapter(base_url="http://127.0.0.1:1")
    try:
        prepared = await adapter.prepare_action(
            context=build_google_context(), action_id=action_id, arguments=arguments
        )
        assert prepared.confirmation_preview.headline == headline
        assert prepared.confirmation_preview.content_sections == ()
        fields: dict[str, str] = {
            field.label: field.value for field in prepared.confirmation_preview.target_fields
        }
        assert (
            fields
            == {
                "gmail_search_messages": {
                    "Query": "in:inbox",
                    "Max Results": "10",
                    "Include Spam/Trash": "False",
                },
                "gmail_get_message": {"Message ID": "message", "Max Body Chars": "16000"},
                "gmail_get_thread": {"Thread ID": "thread", "Max Body Chars Per Message": "8000"},
            }[action_id]
        )
    finally:
        await adapter.close()


@pytest.mark.parametrize("action_id", ["gmail_create_draft", "gmail_send_message"])
@pytest.mark.parametrize("copies", [(), ("cc",), ("bcc",), ("cc", "bcc")])
async def test_outbound_preview_lists_cc_and_bcc_only_when_present(
    *, action_id: str, copies: tuple[str, ...]
) -> None:
    """112.a.3 §5.4: From/To/Subject/Body Format always; Cc and Bcc rows only when non-empty."""
    arguments: dict[str, object] = {"to": ["to@example.com"], "subject": "S", "body": "B"}
    arguments.update({copy: [f"{copy}@example.com"] for copy in copies})
    adapter = GmailConnectorAdapter(base_url="http://127.0.0.1:1")
    try:
        prepared = await adapter.prepare_action(
            context=build_google_context(), action_id=action_id, arguments=arguments
        )
    finally:
        await adapter.close()
    labels: list[str] = [field.label for field in prepared.confirmation_preview.target_fields]
    expected: list[str] = ["From", "To", *(copy.title() for copy in ("cc", "bcc") if copy in copies)]
    assert labels == [*expected, "Subject", "Body Format"]


def test_gmail_tool_descriptions_guide_model_use_and_uncertain_send_reconciliation() -> None:
    """Model-facing descriptions explain each action instead of repeating its identifier."""
    descriptions: dict[str, str] = {
        action.action_id: action.description for action in GmailConnectorAdapter().actions()
    }
    assert all(description != action_id.replace("_", " ") for action_id, description in descriptions.items())
    assert "Gmail search syntax" in descriptions["gmail_search_messages"]
    assert "gmail_reply_to_thread" in descriptions["gmail_create_draft"]
    assert "Do not blindly resend" in descriptions["gmail_send_message"]
    assert "Do not blindly resend" in descriptions["gmail_reply_to_thread"]
