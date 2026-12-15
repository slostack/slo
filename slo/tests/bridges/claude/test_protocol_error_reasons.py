"""Protocol failures carry a logged reason while the public error stays fixed."""

import logging
from collections.abc import AsyncIterator
from typing import Any

import pytest
from claude_agent_sdk._internal.transport import Transport

from src.bridges.claude.sdk.exceptions import ClaudeBridgeError
from src.bridges.claude.sdk.transport import ValidatedClaudeTransport


class OneFrameTransport(Transport):
    """Replace only native wire I/O with one scripted inbound frame."""

    def __init__(self, *, frame: dict[str, Any]) -> None:
        """Retain the single frame to deliver."""
        self._frame = frame

    async def connect(self) -> None:
        """Open nothing; no native executable is launched."""

    async def write(self, data: str) -> None:
        """Discard outbound frames; this probe only reads."""

    async def read_messages(self) -> AsyncIterator[dict[str, Any]]:
        """Yield the scripted frame once."""
        yield self._frame

    async def close(self) -> None:
        """Release nothing."""

    def is_ready(self) -> bool:
        """Report readiness so the wrapper can read."""
        return True

    async def end_input(self) -> None:
        """Close nothing."""


def test_reason_is_logged_once_at_warning_with_exact_format(caplog: pytest.LogCaptureFixture) -> None:
    """The reason code is the only variable part of the single warning line."""
    with caplog.at_level(logging.DEBUG):
        ClaudeBridgeError.protocol_error(reason="echo_block_mismatch")
    records = [r for r in caplog.records if "protocol_error" in r.getMessage()]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert records[0].getMessage() == "claude_bridge protocol_error reason=echo_block_mismatch"


def test_error_code_and_safe_message_are_unchanged() -> None:
    """Adding a reason does not alter what callers and users see."""
    error: ClaudeBridgeError = ClaudeBridgeError.protocol_error(reason="any_reason")
    assert error.code == "stream_protocol_failed"
    assert str(error) == "Malformed or unfinished Claude response."


def test_log_line_and_error_hold_no_payload(caplog: pytest.LogCaptureFixture) -> None:
    """Only the reason code appears; no tool input or text is logged."""
    with caplog.at_level(logging.DEBUG):
        error: ClaudeBridgeError = ClaudeBridgeError.protocol_error(reason="sentinel_reason")
    logged: str = "\n".join(r.getMessage() for r in caplog.records)
    assert logged == "claude_bridge protocol_error reason=sentinel_reason"
    assert "sentinel_reason" not in str(error)


async def test_real_call_site_logs_reason_without_frame_payload(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A transport rejection logs its reason code, never the rejected block's content."""
    secret: str = "PAYLOAD_SENTINEL_tool_input_text"
    frame: dict[str, Any] = {
        "type": "assistant",
        "message": {"content": [{"type": "image", "data": secret}]},
    }
    transport = ValidatedClaudeTransport(transport=OneFrameTransport(frame=frame))
    with caplog.at_level(logging.DEBUG), pytest.raises(ClaudeBridgeError) as raised:
        async for _ in transport.read_messages():
            pass
    logged: str = "\n".join(r.getMessage() for r in caplog.records)
    assert logged == "claude_bridge protocol_error reason=assistant_block_type_unsupported"
    assert secret not in logged
    assert raised.value.code == "stream_protocol_failed"
    assert str(raised.value) == "Malformed or unfinished Claude response."


def test_reason_keyword_is_required() -> None:
    """A call without a reason is a programming error, not a silent default."""
    with pytest.raises(TypeError):
        ClaudeBridgeError.protocol_error()  # type: ignore[call-arg]
