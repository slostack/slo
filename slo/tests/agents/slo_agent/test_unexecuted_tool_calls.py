"""Tests for finding tool calls a model wrote as answer text."""

import pytest

from src.agents.slo_agent.unexecuted_tool_calls import UnexecutedToolCalls

_CALL: str = '<invoke name="Bash">'


def _real_calls(*, count: int) -> str:
    """Build an answer with ``count`` calls written as text, each on its own line."""
    blocks: list[str] = [
        f'{_CALL}\n<parameter name="command">ls</parameter>\n</invoke>' for _ in range(count)
    ]
    return "Let me check.\n\n" + "\n\n".join(blocks) + "\n"


@pytest.mark.parametrize(
    argnames=("answer_text", "expected"),
    argvalues=[
        pytest.param(_real_calls(count=9), 9, id="real_calls"),
        pytest.param(f"Example:\n\n```xml\n{_CALL}\n```\nDone.", 0, id="backtick_fence"),
        pytest.param(f"Example:\n\n~~~\n{_CALL}\n~~~\nDone.", 0, id="tilde_fence"),
        pytest.param(f"````\n```\n{_CALL}\n```\n````\n", 0, id="short_inner_fence_does_not_close"),
        pytest.param(f"~~~\n```\n{_CALL}\n", 0, id="other_character_does_not_close"),
        pytest.param(f"```\n{_CALL}\n```\n{_CALL}\n", 1, id="call_after_closed_fence"),
        pytest.param(f"Use the {_CALL} tag to call tools, e.g. `{_CALL}`.", 0, id="inline_mention"),
        pytest.param(f"    {_CALL}\n", 0, id="four_spaces_is_indented_code"),
        pytest.param(f"   {_CALL}\n", 1, id="three_spaces_counts"),
        pytest.param(f'Run now:\n{_CALL}\n<parameter name="command">ls', 1, id="unclosed_call"),
        pytest.param("", 0, id="empty"),
    ],
)
def test_count(answer_text: str, expected: int) -> None:
    """Only a line holding just an invoke tag, outside fences, is a written tool call."""
    assert UnexecutedToolCalls.count(answer_text=answer_text) == expected


def test_warning_wording_is_singular_for_one_call() -> None:
    """One call reads as '1 tool call ... was', several as 'N tool calls ... were'."""
    assert UnexecutedToolCalls.warning(count=1) == (
        "⚠ 1 tool call in this answer was written as text. It never ran, so treat any result in it as invented."
    )
    assert UnexecutedToolCalls.warning(count=9) == (
        "⚠ 9 tool calls in this answer were written as text. None of them ran, "
        "so treat any results in it as invented."
    )
