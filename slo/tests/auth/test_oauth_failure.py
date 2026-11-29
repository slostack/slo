"""Tests for the OAuth failure code and copy that ``OAuthFailureDAO`` owns (113.a.2.8 §5)."""

import pytest

from src.auth.credential_dao import ProviderName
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
from src.auth.oauth_failure import OAuthFailureCode, OAuthFailureDAO


class _StateMismatchSubclass(OAuthStateError):
    """A subclass of a known OAuth error; the exact-type rule must not match it."""


class TestOAuthFailureDAOFromError:
    """Each OAuth exception maps to one failure code and its fixed user-facing copy."""

    @pytest.mark.parametrize(
        ("error", "expected_code", "expected_message"),
        [
            pytest.param(
                OAuthStateError(),
                "state_mismatch",
                "Sign-in failed: state mismatch. Use Back to retry.",
                id="state_mismatch",
            ),
            pytest.param(
                OAuthCallbackPortInUseError(port=1455),
                "callback_port_in_use",
                "Sign-in failed: Slo could not bind the local callback port. "
                "Another process may already be using it. Free the port and retry.",
                id="callback_port_in_use",
            ),
            pytest.param(
                OAuthDeviceAuthorizationUnsupportedError(provider=ProviderName.ANTHROPIC),
                "device_unsupported",
                "Device sign-in is not available for this provider. Use browser sign-in.",
                id="device_unsupported",
            ),
            pytest.param(
                OAuthDeviceAuthorizationExpiredError(provider=ProviderName.OPENAI),
                "device_expired",
                "Device sign-in expired. Use Back to start a new attempt.",
                id="device_expired",
            ),
            pytest.param(
                OAuthDeviceAuthorizationDeniedError(provider=ProviderName.OPENAI),
                "device_denied",
                "Device sign-in was denied. Use Back to retry.",
                id="device_denied",
            ),
            pytest.param(
                OAuthDeviceAuthorizationProtocolError(provider=ProviderName.OPENAI),
                "device_failed",
                "Device sign-in failed. Use Back to retry.",
                id="device_failed",
            ),
            pytest.param(
                OAuthTokenError(status=500),
                "token_rejected",
                "Sign-in failed. Use Back to retry.",
                id="token_rejected",
            ),
            pytest.param(
                OAuthTimeoutError(kind="attempt"),
                "attempt_expired",
                "Sign-in was not completed in time. Use Back to start a new attempt.",
                id="attempt_expired",
            ),
            pytest.param(
                OAuthTimeoutError(kind="callback"),
                "timed_out",
                "Sign-in timed out. Use Back to retry.",
                id="timed_out",
            ),
        ],
    )
    def test_from_error_returns_code_and_copy_when_exception_is_a_known_oauth_error(
        self,
        error: BaseException,
        expected_code: OAuthFailureCode,
        expected_message: str,
    ) -> None:
        """WHEN a known OAuth exception is mapped THEN it yields the §5 code and fixed copy."""
        failure: OAuthFailureDAO = OAuthFailureDAO.from_error(error=error)

        assert (failure.code, failure.message) == (expected_code, expected_message)

    def test_from_error_returns_sign_in_failed_when_exception_is_unknown(self) -> None:
        """WHEN an exception outside the §5 table is mapped THEN it yields the generic copy and drops its text."""
        failure: OAuthFailureDAO = OAuthFailureDAO.from_error(error=RuntimeError("secret-bearing detail"))

        assert (failure.code, failure.message) == ("sign_in_failed", "Sign-in failed. Use Back to retry.")
        assert "secret-bearing detail" not in failure.message

    def test_from_error_returns_sign_in_failed_when_exception_is_a_subclass_of_a_known_error(self) -> None:
        """WHEN a subclass of a known OAuth error is mapped THEN the exact-type rule yields sign_in_failed."""
        failure: OAuthFailureDAO = OAuthFailureDAO.from_error(error=_StateMismatchSubclass())

        assert failure.code == "sign_in_failed"
