"""Map OAuth sign-in exceptions to one failure code and its fixed user-facing copy (113.a.2.8 §5).

The TUI modal and the desktop sign-in service both show this copy, so the table lives in one place.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.auth.oauth_errors import (
    OAuthCallbackPortInUseError,
    OAuthDeviceAuthorizationDeniedError,
    OAuthDeviceAuthorizationExpiredError,
    OAuthDeviceAuthorizationProtocolError,
    OAuthDeviceAuthorizationUnsupportedError,
    OAuthStateError,
    OAuthTimeoutError,
    OAuthTokenError,
)

__all__ = ["OAuthFailureCode", "OAuthFailureDAO"]

OAuthFailureCode = Literal[
    "state_mismatch",
    "callback_port_in_use",
    "device_unsupported",
    "device_expired",
    "device_denied",
    "device_failed",
    "token_rejected",
    "attempt_expired",
    "timed_out",
    "sign_in_failed",
]

_FAILURE_CODE_BY_ERROR_TYPE: dict[type[BaseException], OAuthFailureCode] = {
    OAuthStateError: "state_mismatch",
    OAuthCallbackPortInUseError: "callback_port_in_use",
    OAuthDeviceAuthorizationUnsupportedError: "device_unsupported",
    OAuthDeviceAuthorizationExpiredError: "device_expired",
    OAuthDeviceAuthorizationDeniedError: "device_denied",
    OAuthDeviceAuthorizationProtocolError: "device_failed",
    OAuthTokenError: "token_rejected",
}
"""Exact exception type to failure code. Subclasses are not matched and fall to ``sign_in_failed``.

``OAuthTimeoutError`` is absent on purpose: its ``kind`` decides between two codes.
"""

_MESSAGE_BY_FAILURE_CODE: dict[OAuthFailureCode, str] = {
    "state_mismatch": "Sign-in failed: state mismatch. Use Back to retry.",
    "callback_port_in_use": (
        "Sign-in failed: Slo could not bind the local callback port. "
        "Another process may already be using it. Free the port and retry."
    ),
    "device_unsupported": "Device sign-in is not available for this provider. Use browser sign-in.",
    "device_expired": "Device sign-in expired. Use Back to start a new attempt.",
    "device_denied": "Device sign-in was denied. Use Back to retry.",
    "device_failed": "Device sign-in failed. Use Back to retry.",
    "token_rejected": "Sign-in failed. Use Back to retry.",
    "attempt_expired": "Sign-in was not completed in time. Use Back to start a new attempt.",
    "timed_out": "Sign-in timed out. Use Back to retry.",
    "sign_in_failed": "Sign-in failed. Use Back to retry.",
}
"""Fixed copy per code. Never carries exception text, keys, response bodies, URLs or tokens."""


class OAuthFailureDAO(BaseModel):
    """One OAuth sign-in failure: a stable code for callers and fixed copy for the operator."""

    model_config = ConfigDict(frozen=True)

    code: OAuthFailureCode = Field(description="Stable §5 failure code callers branch on.")
    message: str = Field(description="Fixed, safe copy for the person. Never exception text or a secret.")

    @classmethod
    def from_error(cls, *, error: BaseException) -> "OAuthFailureDAO":
        """Map one sign-in exception to its failure code and copy.

        WHAT: Resolves the code by type. An ``OAuthTimeoutError`` is resolved by its ``kind`` first;
            every other error is matched by exact type. Pure: it logs nothing, so the caller decides
            whether an unknown failure is worth a log line.
        WHO: AuthenticationScreen._render_oauth_error for every failed TUI sign-in task, and
            SignInAttempt._run_sign_in for every failed desktop sign-in attempt.
        WHEN: After a sign-in task has raised, before its failure is shown to the operator.

        Args:
            error (BaseException): The exception the sign-in task raised.

        Returns:
            OAuthFailureDAO: The §5 code and its fixed copy. Unknown errors and subclasses of known
                errors return the ``sign_in_failed`` code.
        """
        code: OAuthFailureCode = cls._code_for(error=error)
        return cls(code=code, message=_MESSAGE_BY_FAILURE_CODE[code])

    @classmethod
    def _code_for(cls, *, error: BaseException) -> OAuthFailureCode:
        """Choose the failure code for one exception, deadline kind first.

        Args:
            error (BaseException): The exception the sign-in task raised.

        Returns:
            OAuthFailureCode: The kind-specific timeout code, the exact-type code, or ``sign_in_failed``.
        """
        if isinstance(error, OAuthTimeoutError):
            return "attempt_expired" if error.kind == "attempt" else "timed_out"
        return _FAILURE_CODE_BY_ERROR_TYPE.get(type(error), "sign_in_failed")
