"""Header grammar of ``McpTokenInputDAO`` (spec 121, section 9.1): pure parsing, no server, no I/O."""

from __future__ import annotations

from typing import Optional

import pytest

from src.connectors.errors import ConnectorConfigError
from src.connectors.mcp.server import McpTokenInputDAO


@pytest.mark.parametrize(
    "header",
    ["Authorization: Bearer abc123", "authorization:bearer abc123", "Authorization: abc123"],
)
def test_parse_returns_token_when_header_table_row_is_accepted(header: str) -> None:
    """Every accepted row yields the token, and the token never shows in repr or str."""
    token_input: Optional[McpTokenInputDAO] = McpTokenInputDAO.from_options(
        headers=[header], token_prompt=False
    )

    assert token_input is not None
    assert token_input.token == "abc123"
    assert "abc123" not in repr(token_input)
    assert "abc123" not in str(token_input)


@pytest.mark.parametrize(
    ("headers", "token_prompt", "expected_code"),
    [
        (["Authorization Bearer secretvalue"], False, "mcp_header_invalid"),
        ([": Bearer secretvalue"], False, "mcp_header_invalid"),
        (["Authorization:"], False, "mcp_header_invalid"),
        (["Authorization: Bearer"], False, "mcp_header_invalid"),
        (["authorization: bearer"], False, "mcp_header_invalid"),
        (["X-Api-Key: secretvalue"], False, "mcp_header_unsupported"),
        (["Authorization: Basic c2VjcmV0dmFsdWU="], False, "mcp_header_unsupported"),
        (["Authorization: Bearer secretvalue extra"], False, "mcp_header_unsupported"),
        (
            ["Authorization: Bearer secretone", "Authorization: Bearer secrettwo"],
            False,
            "mcp_header_duplicate",
        ),
        (["Authorization: Bearer secretone", "X-Api-Key: secrettwo"], False, "mcp_header_unsupported"),
        (["Authorization: Bearer secretvalue"], True, "mcp_token_source_conflict"),
    ],
)
def test_parse_rejects_header_with_code_when_header_table_row_is_invalid_or_unsupported(
    headers: list[str], token_prompt: bool, expected_code: str
) -> None:
    """Each rejected row raises its code, and the error text never carries the header value."""
    with pytest.raises(ConnectorConfigError) as raised:
        McpTokenInputDAO.from_options(headers=headers, token_prompt=token_prompt)

    assert raised.value.error_code == expected_code
    assert "secret" not in str(raised.value)
    assert "Bearer" not in str(raised.value)


def test_parse_returns_none_when_no_token_option_is_given() -> None:
    """With neither option there is no token input."""
    assert McpTokenInputDAO.from_options(headers=[], token_prompt=False) is None


def test_parse_returns_prompt_input_without_token_when_token_prompt_is_given() -> None:
    """--token-prompt yields an input that holds no token (the hidden prompt supplies it)."""
    token_input: Optional[McpTokenInputDAO] = McpTokenInputDAO.from_options(headers=[], token_prompt=True)

    assert token_input is not None
    assert token_input.token is None
