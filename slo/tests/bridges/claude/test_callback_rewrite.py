"""Accept the CLI's decoded escape tokens in tool callbacks while executing streamed arguments."""

import asyncio
from typing import Any

import pytest

from src.bridges.claude.sdk.dao import (
    ClaudeInteractionBindingDAO,
    ClaudeToolCallDAO,
    ClaudeToolDefinitionDAO,
)
from src.bridges.claude.sdk.exceptions import ClaudeBridgeError
from src.bridges.claude.sdk.tool_bridge import ClaudeToolBridge

BACKSLASH = chr(92)
STREAMED_TEXT = f"price {BACKSLASH}u00a7 only"
DECODED_TEXT = f"price {chr(0x00A7)} only"
TOOL_CALL_ID = "toolu_1"


def tool_bridge() -> ClaudeToolBridge:
    """Assemble a bridge with two raw tools and no native activity."""
    return ClaudeToolBridge.register(
        binding=ClaudeInteractionBindingDAO(
            session_id="session", invocation_id="invocation", binding_version=0
        ),
        tools=(
            ClaudeToolDefinitionDAO(
                name="write", description="Write", input_schema={"type": "object", "properties": {}}
            ),
            ClaudeToolDefinitionDAO(
                name="read", description="Read", input_schema={"type": "object", "properties": {}}
            ),
        ),
    )


def streamed_call(*, arguments: dict[str, Any] | None = None, name: str = "write") -> ClaudeToolCallDAO:
    """Build the call the model streamed, carrying the literal escape token."""
    return ClaudeToolCallDAO(
        tool_call_id=TOOL_CALL_ID,
        name=name,
        arguments=arguments if arguments is not None else {"text": STREAMED_TEXT, "n": 1},
    )


async def callback_first(
    *, bridge: ClaudeToolBridge, callback_arguments: dict[str, Any], published: ClaudeToolCallDAO
) -> asyncio.Task[Any]:
    """Park the callback, then publish the streamed batch; return the callback task."""
    task = asyncio.create_task(
        bridge.wait_for_tool_result(tool_call_id=TOOL_CALL_ID, name="write", arguments=callback_arguments)
    )
    await asyncio.sleep(0)
    bridge.publish_tool_batch(response_id="r1", tool_calls=(published,))
    return task


async def stream_first(
    *, bridge: ClaudeToolBridge, callback_arguments: dict[str, Any], published: ClaudeToolCallDAO
) -> asyncio.Task[Any]:
    """Publish the streamed batch, then deliver the callback; return the callback task."""
    bridge.publish_tool_batch(response_id="r1", tool_calls=(published,))
    task = asyncio.create_task(
        bridge.wait_for_tool_result(tool_call_id=TOOL_CALL_ID, name="write", arguments=callback_arguments)
    )
    await asyncio.sleep(0)
    return task


ORDERS = [callback_first, stream_first]


@pytest.mark.parametrize("order", ORDERS)
async def test_rewritten_callback_is_accepted_and_streamed_token_is_kept(order: Any) -> None:
    """A decoded callback correlates in either order; the expected call keeps the escape token."""
    bridge = tool_bridge()
    task = await order(
        bridge=bridge,
        callback_arguments={"text": DECODED_TEXT, "n": 1},
        published=streamed_call(),
    )
    assert not task.done()
    assert bridge.expected_calls[TOOL_CALL_ID].arguments == {"text": STREAMED_TEXT, "n": 1}
    assert BACKSLASH + "u00a7" in bridge.expected_calls[TOOL_CALL_ID].arguments["text"]
    assert DECODED_TEXT not in bridge.expected_calls[TOOL_CALL_ID].arguments["text"]
    await bridge.close()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("order", ORDERS)
@pytest.mark.parametrize(
    "callback_arguments",
    [
        {"text": DECODED_TEXT + " extra", "n": 1},
        {"text": DECODED_TEXT, "n": True},
        {"text": DECODED_TEXT},
        {"text": STREAMED_TEXT.replace("price", "cost"), "n": 1},
        {"text": DECODED_TEXT, "n": 1, "path": "x"},
    ],
)
async def test_any_other_argument_difference_fails_correlation(
    order: Any, callback_arguments: dict[str, Any]
) -> None:
    """Only the rewrite rule is tolerated; every other difference seals the bridge."""
    bridge = tool_bridge()
    with pytest.raises(ClaudeBridgeError) as raised:
        task = await order(bridge=bridge, callback_arguments=callback_arguments, published=streamed_call())
        await task
    assert raised.value.code == "tool_correlation_failed"
    assert bridge._closed


@pytest.mark.parametrize("order", ORDERS)
async def test_escaped_backslash_is_not_rewritten_during_correlation(order: Any) -> None:
    """An escaped backslash before the token is literal text, so a decoded callback fails."""
    bridge = tool_bridge()
    escaped = {"text": f"price {BACKSLASH}{BACKSLASH}u00a7 only", "n": 1}
    decoded = {"text": f"price {BACKSLASH}{chr(0x00A7)} only", "n": 1}
    with pytest.raises(ClaudeBridgeError) as raised:
        task = await order(
            bridge=bridge, callback_arguments=decoded, published=streamed_call(arguments=escaped)
        )
        await task
    assert raised.value.code == "tool_correlation_failed"
    assert bridge._closed


@pytest.mark.parametrize("order", ORDERS)
async def test_rewritten_callback_with_another_name_fails_correlation(order: Any) -> None:
    """The name stays exact: a decoded callback for a different tool seals the bridge."""
    bridge = tool_bridge()
    with pytest.raises(ClaudeBridgeError) as raised:
        task = await order(
            bridge=bridge,
            callback_arguments={"text": DECODED_TEXT, "n": 1},
            published=streamed_call(name="read"),
        )
        await task
    assert raised.value.code == "tool_correlation_failed"
    assert bridge._closed


@pytest.mark.parametrize("order", ORDERS)
async def test_exact_callback_still_accepted(order: Any) -> None:
    """An unchanged callback keeps correlating."""
    bridge = tool_bridge()
    task = await order(
        bridge=bridge,
        callback_arguments={"text": STREAMED_TEXT, "n": 1},
        published=streamed_call(),
    )
    assert not task.done()
    await bridge.close()
    await asyncio.gather(task, return_exceptions=True)
