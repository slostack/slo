"""The bash tool never takes key presses meant for Slo (spec 119.a.1)."""

import pytest

from src.agents.tools.bash import bash_tool
from tests.agents.conftest import UserTerminal

_KEYS: str = "abcdefghijklmnopqrstuvwxyz"


async def test_command_that_reads_input_leaves_typed_keys_for_slo(user_terminal: UserTerminal) -> None:
    """``cat`` sees end of input at once, and every typed key is still waiting for Slo."""
    user_terminal.type_keys(keys=_KEYS)

    result: str = await bash_tool.ainvoke({"command": "cat", "timeout": 2})

    assert result == "exit_code: 0\n"
    assert user_terminal.unread_keys() == _KEYS


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("printf yes | cat", "exit_code: 0\nyes"),
        ("cat <<< yes", "exit_code: 0\nyes\n"),
        ("read -r answer || echo no-answer", "exit_code: 0\nno-answer\n"),
    ],
)
async def test_explicit_input_still_reaches_the_command(
    user_terminal: UserTerminal, command: str, expected: str
) -> None:
    """Pipes and redirects win over the empty default; a bare prompt gets no answer."""
    user_terminal.type_keys(keys=_KEYS)

    assert await bash_tool.ainvoke({"command": command, "timeout": 2}) == expected
    assert user_terminal.unread_keys() == _KEYS


def test_description_tells_the_agent_that_commands_have_no_input() -> None:
    """Every agent that sees the tool also sees the no-input rule."""
    assert "Commands run without input" in bash_tool.description
