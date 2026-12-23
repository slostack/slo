"""Pure parsing contracts for operator-typed MCP server names (spec 121, section 9.1)."""

from __future__ import annotations

import pytest

from src.connectors.errors import ConnectorConfigError
from src.connectors.mcp.server import McpServerNameDAO


@pytest.mark.parametrize(
    ("typed_name", "expected_connector_id"),
    (
        ("My-Server", "my_server"),
        ("my-server", "my_server"),
        ("my_server", "my_server"),
        ("MY_SERVER", "my_server"),
        ("ab", "ab"),
        ("a" + "b" * 47, "a" + "b" * 47),
    ),
)
def test_parse_maps_hyphen_and_case_to_connector_id_when_name_is_valid(
    typed_name: str, expected_connector_id: str
) -> None:
    """The typed spelling is kept as display name; the connector id is its canonical form."""
    parsed_name: McpServerNameDAO = McpServerNameDAO.parse(text=typed_name)

    assert parsed_name.display_name == typed_name
    assert parsed_name.connector_id == expected_connector_id


@pytest.mark.parametrize(
    "invalid_name", ("1abc", "a", "-abc", "_abc", "my server", "my.server", "", " abc", "ab\n")
)
def test_parse_rejects_name_when_it_starts_with_digit_is_one_character_or_has_spaces(
    invalid_name: str,
) -> None:
    """Names must start with a letter, hold 2 to 48 safe characters and contain no spaces."""
    with pytest.raises(ConnectorConfigError) as error:
        McpServerNameDAO.parse(text=invalid_name)

    assert error.value.error_code == "mcp_server_name_invalid"


def test_parse_rejects_name_when_longer_than_48_characters() -> None:
    """Forty-nine characters is one too many."""
    with pytest.raises(ConnectorConfigError) as error:
        McpServerNameDAO.parse(text="a" * 49)

    assert error.value.error_code == "mcp_server_name_invalid"
