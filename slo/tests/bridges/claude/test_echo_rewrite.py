"""Echo corroboration accepts the CLI's Unicode-escape rewrite and nothing broader.

The bundled CLI decodes escape tokens inside tool-input strings before echoing the
assistant message. Slo must still publish the streamed arguments.
"""

import json
import logging
from typing import Any

import pytest
from claude_agent_sdk import AssistantMessage
from claude_agent_sdk._internal.message_parser import parse_message

from src.bridges.claude.sdk.exceptions import ClaudeBridgeError
from src.bridges.claude.sdk.response import NativeResponseAssembly

BACKSLASH = chr(92)
# A literal escape token for U+00A0, built at runtime, and the character the CLI turns it into.
STREAMED_TOKEN = f"{BACKSLASH}u00a0"
DECODED_CHARACTER = chr(0x00A0)
TOOL_NAME = "mcp__slo__write"


def echo(*, content: list[dict[str, Any]]) -> AssistantMessage:
    """Parse an assistant echo for response ``one`` through the official SDK parser."""
    message = parse_message(
        {
            "type": "assistant",
            "uuid": "echo",
            "message": {"id": "one", "model": "claude", "content": content},
        }
    )
    assert isinstance(message, AssistantMessage)
    return message


def tool_use(*, input: dict[str, Any], tool_id: str = "call-1", name: str = TOOL_NAME) -> dict[str, Any]:
    """Build an echoed tool_use block."""
    return {"type": "tool_use", "id": tool_id, "name": name, "input": input}


def streamed_assembly(*, arguments: dict[str, Any]) -> NativeResponseAssembly:
    """Open response ``one`` and stream one complete tool call, without message_stop."""
    assembly = NativeResponseAssembly()
    assembly.consume(event={"type": "message_start", "message": {"id": "one"}})
    start = {"type": "tool_use", "id": "call-1", "name": TOOL_NAME, "input": {}}
    assembly.consume(event={"type": "content_block_start", "index": 0, "content_block": start})
    delta = {"type": "input_json_delta", "partial_json": json.dumps(arguments)}
    assembly.consume(event={"type": "content_block_delta", "index": 0, "delta": delta})
    assembly.consume(event={"type": "content_block_stop", "index": 0})
    assembly.consume(event={"type": "message_delta", "delta": {"stop_reason": "tool_use"}})
    return assembly


def streamed_arguments() -> dict[str, Any]:
    """Arguments whose string value carries a literal escape token."""
    return {"path": f"a{STREAMED_TOKEN}b", "flag": True}


def rewritten_arguments() -> dict[str, Any]:
    """The same arguments after the CLI decoded the token."""
    return {"path": f"a{DECODED_CHARACTER}b", "flag": True}


def test_rewritten_echo_is_accepted_before_message_stop() -> None:
    """Fix 1: an echo that arrives while the response is open is accepted at message_stop."""
    assembly = streamed_assembly(arguments=streamed_arguments())
    assembly.reconcile_echo(message=echo(content=[tool_use(input=rewritten_arguments())]))
    assembly.consume(event={"type": "message_stop"})
    assert [call.tool_call_id for call in assembly.calls] == ["call-1"]


def test_rewritten_echo_is_accepted_after_message_stop() -> None:
    """Fix 1: an echo that arrives after the response closed is accepted."""
    assembly = streamed_assembly(arguments=streamed_arguments())
    assembly.consume(event={"type": "message_stop"})
    assembly.reconcile_echo(message=echo(content=[tool_use(input=rewritten_arguments())]))
    assert [call.tool_call_id for call in assembly.calls] == ["call-1"]


@pytest.mark.parametrize("echo_first", [True, False])
def test_published_call_keeps_the_streamed_token(echo_first: bool) -> None:
    """Fix 3: Slo executes the streamed arguments, never the rewritten echo."""
    assembly = streamed_assembly(arguments=streamed_arguments())
    message = echo(content=[tool_use(input=rewritten_arguments())])
    if echo_first:
        assembly.reconcile_echo(message=message)
    assembly.consume(event={"type": "message_stop"})
    if not echo_first:
        assembly.reconcile_echo(message=message)
    (call,) = assembly.calls
    assert call.arguments["path"] == f"a{STREAMED_TOKEN}b"
    assert DECODED_CHARACTER not in call.arguments["path"]


@pytest.mark.parametrize(
    "block",
    [
        pytest.param(tool_use(input={"path": f"z{DECODED_CHARACTER}b", "flag": True}), id="changed-path"),
        pytest.param(tool_use(input={"path": f"a{DECODED_CHARACTER}b extra", "flag": True}), id="extra-text"),
        pytest.param(tool_use(input=rewritten_arguments(), tool_id="call-2"), id="different-id"),
        pytest.param(tool_use(input=rewritten_arguments(), name="mcp__slo__read"), id="different-name"),
        pytest.param(tool_use(input={"path": f"a{DECODED_CHARACTER}b", "flag": 1}), id="bool-vs-number"),
    ],
)
def test_any_other_difference_is_rejected(block: dict[str, Any], caplog: pytest.LogCaptureFixture) -> None:
    """Fix 1: everything except the exact rewrite stays an echo mismatch."""
    assembly = streamed_assembly(arguments=streamed_arguments())
    assembly.consume(event={"type": "message_stop"})
    caplog.clear()
    with caplog.at_level(logging.WARNING), pytest.raises(ClaudeBridgeError) as raised:
        assembly.reconcile_echo(message=echo(content=[block]))
    assert raised.value.code == "stream_protocol_failed"
    assert "claude_bridge protocol_error reason=echo_block_mismatch" in caplog.messages


def test_same_tool_arguments_is_exact_or_rewritten() -> None:
    """The single comparison owner accepts equality or the rewrite, and nothing else."""
    same = NativeResponseAssembly.same_tool_arguments
    assert same(streamed={"a": 1}, received={"a": 1})
    assert same(streamed=streamed_arguments(), received=rewritten_arguments())
    assert not same(streamed={"a": True}, received={"a": 1})
    assert not same(streamed=rewritten_arguments(), received=streamed_arguments())
