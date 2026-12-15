"""Sanitized operational failures at the native boundary."""

import logging
from datetime import datetime, timedelta

_LOGGER: logging.Logger = logging.getLogger(__name__)


class ClaudeBridgeError(RuntimeError):
    """A fixed safe explanation; raw native exceptions must not cross this seam."""

    def __init__(self, *, code: str, safe_message: str) -> None:
        """Retain the safe failure code and bounded public guidance."""
        self.code: str = code
        super().__init__(safe_message[:300])

    @classmethod
    def protocol_error(cls, *, reason: str) -> "ClaudeBridgeError":
        """Construct the fixed payload-free failure for malformed native responses.

        Args:
            reason (str): Snake_case code naming the check that failed; never payload data.

        Returns:
            A new safe error; no native content or lifecycle state is retained.
        """
        _LOGGER.warning("claude_bridge protocol_error reason=%s", reason)
        return ClaudeBridgeError(
            code="stream_protocol_failed", safe_message="Malformed or unfinished Claude response."
        )

    @classmethod
    def tool_input_malformed(cls, *, rejected_in_a_row: int) -> "ClaudeBridgeError":
        """Construct the fixed failure for Claude repeating tool input the CLI cannot parse.

        Args:
            rejected_in_a_row (int): Consecutive responses that held a refused call.

        Returns:
            A new safe error; no tool input is retained.
        """
        return ClaudeBridgeError(
            code="tool_input_malformed",
            safe_message=f"Claude sent unreadable tool input {rejected_in_a_row} times in a row.",
        )


class ClaudeQuotaExceededError(ClaudeBridgeError):
    """A scope-validated provider rejection, exposed only after native closure."""

    def __init__(self, *, reset_at: datetime | None = None) -> None:
        """Build fixed public guidance from an optional normalized UTC reset instant.

        Raises:
            ValueError: The supplied datetime is naive or not UTC.
        """
        if reset_at is not None and reset_at.utcoffset() != timedelta(0):
            raise ValueError("Quota reset must be timezone-aware UTC.")
        self.reset_at: datetime | None = reset_at
        guidance: str = (
            "Claude usage limit reached. No automatic retry was made. "
            "Continue explicitly in this Slo session after the limit clears; "
            "review completed work before repeating actions."
        )
        if reset_at is not None:
            guidance += f" Provider reset: {reset_at.isoformat()}."
        super().__init__(code="quota_exceeded", safe_message=guidance)


class ClaudeSubmissionNotStartedError(ClaudeBridgeError):
    """Proven no query attempt and settled cleanup; an explicit new attempt is safe."""

    def __init__(
        self,
        *,
        safe_message: str,
        code: str = "submission_not_started",
        retryable: bool = False,
    ) -> None:
        """Separate safe submission proof from permission for automatic recovery.

        Authentication and configuration failures remain explicit-only. The SDK
        runtime enables automatic recovery only for a demonstrated transient
        connect failure after joining cleanup; callers must still enforce a budget.
        """
        self.retryable: bool = retryable
        super().__init__(code=code, safe_message=safe_message)
