"""Wire contract for provider authentication on the helper protocol (113.a.2.8 §9.2).

Pure DAO tests: ``src/desktop/protocol.py`` is the only owner of these shapes, so the tests
validate wire-shaped dicts through ``model_validate``, the same entry point ``_payload_of``
uses. Secret-bearing payloads are also checked for the no-leak rule (acceptance A12): neither
``repr`` nor a validation error may echo an API key or an authorization response.
"""

from __future__ import annotations

from typing import Any, Optional, get_args
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

import src.desktop.protocol as desktop_protocol
from src.auth.credential_dao import ProviderName
from src.desktop.protocol import (
    CancelProviderSignInPayloadDAO,
    DesktopErrorCode,
    DesktopErrorDAO,
    DesktopEventFrameDAO,
    DesktopOperation,
    StartProviderSignInPayloadDAO,
    SubmitAuthorizationResponsePayloadDAO,
)

API_KEY_SECRET: str = "sk-test-9Q4vZ7wLp2RxT8mKd0Nb"
"""A distinctive fake key: asserting that no fragment of it is present proves the value did not leak."""

SECRET_FRAGMENT_LENGTH: int = 12


def leaks_secret_fragment(*, text: str, secret: str) -> bool:
    """Return True when any ``SECRET_FRAGMENT_LENGTH``-character slice of the secret appears in the text.

    Pydantic truncates long input values inside its error text instead of omitting them, so a
    prefix or suffix of a key can survive. A whole-value check alone would miss that partial leak.

    Args:
        text (str): Text to inspect, such as a repr or a validation error message.
        secret (str): The secret whose fragments must not appear.

    Returns:
        bool: True when a fragment of the secret is found in the text.
    """
    return any(
        secret[start : start + SECRET_FRAGMENT_LENGTH] in text
        for start in range(len(secret) - SECRET_FRAGMENT_LENGTH + 1)
    )


SIGN_IN_OPERATIONS: tuple[DesktopOperation, ...] = (
    "list_provider_authentications",
    "start_provider_sign_in",
    "submit_authorization_response",
    "cancel_provider_sign_in",
)
SIGN_IN_ERROR_CODES: tuple[DesktopErrorCode, ...] = (
    "sign_in_in_progress",
    "sign_in_not_found",
    "sign_in_method_unsupported",
    "authorization_response_already_submitted",
    "credential_store_unavailable",
)


@pytest.mark.parametrize("operation", SIGN_IN_OPERATIONS)
def test_desktop_operation_includes_sign_in_operation_when_protocol_declares_operations(
    operation: DesktopOperation,
) -> None:
    """WHEN the helper protocol lists its operations THEN each provider sign-in operation is declared.

    The router validates operation names itself, so the Literal is the only check here.
    """
    assert operation in get_args(DesktopOperation)


@pytest.mark.parametrize("code", SIGN_IN_ERROR_CODES)
def test_desktop_error_dao_accepts_code_when_code_is_sign_in_error(code: DesktopErrorCode) -> None:
    """WHEN a sign-in failure is reported with its stable code THEN the error DAO accepts that code."""
    error: DesktopErrorDAO = DesktopErrorDAO(code=code, message="Sign-in could not continue.")

    assert error.code == code


def test_desktop_event_frame_accepts_authentication_update_when_helper_sends_sign_in_update() -> None:
    """WHEN the helper pushes a sign-in update THEN the event frame accepts the authentication_update kind.

    Lifetime: the frame belongs to one sign-in attempt, whose id is the subscription id.
    """
    frame: DesktopEventFrameDAO = DesktopEventFrameDAO(
        subscription_id=uuid4(),
        event="authentication_update",
        payload={"stage": "verifying"},
    )

    assert frame.event == "authentication_update"


def test_protocol_module_exports_sign_in_names_when_module_is_imported() -> None:
    """WHEN the protocol module's public names are read THEN the sign-in shapes are listed in __all__."""
    exported: tuple[str, ...] = tuple(desktop_protocol.__all__)

    assert "SignInMethod" in exported
    assert "StartProviderSignInPayloadDAO" in exported
    assert "SubmitAuthorizationResponsePayloadDAO" in exported
    assert "CancelProviderSignInPayloadDAO" in exported


# ── start_provider_sign_in payload ───────────────────────────────────────────


def build_start_sign_in_wire(
    *,
    method: str = "api_key",
    api_key: Optional[str] = API_KEY_SECRET,
    provider: str = "anthropic",
) -> dict[str, Any]:
    """Return a wire-shaped ``start_provider_sign_in`` payload with a fresh attempt id.

    Args:
        method (str): Sign-in method on the wire. Defaults to ``api_key``.
        api_key (Optional[str]): Key on the wire, or None when the field is omitted. Defaults to the fake key.
        provider (str): Provider on the wire. Defaults to ``anthropic``.

    Returns:
        dict[str, Any]: The payload as the renderer sends it, before validation.
    """
    return {"attempt_id": str(uuid4()), "provider": provider, "method": method, "api_key": api_key}


def test_start_payload_keeps_key_text_when_method_is_api_key() -> None:
    """WHEN an api_key sign-in carries a key THEN the payload keeps the key text and maps the provider."""
    payload: StartProviderSignInPayloadDAO = StartProviderSignInPayloadDAO.model_validate(
        build_start_sign_in_wire(method="api_key", api_key=API_KEY_SECRET, provider="anthropic")
    )

    assert payload.api_key == API_KEY_SECRET
    assert payload.provider is ProviderName.ANTHROPIC


@pytest.mark.parametrize(
    "pasted_key",
    [f"  {API_KEY_SECRET}", f"{API_KEY_SECRET}\n", f"\t{API_KEY_SECRET} \r\n"],
    ids=["leading-spaces", "trailing-newline", "both-sides"],
)
def test_start_payload_trims_surrounding_whitespace_when_key_is_pasted_with_it(pasted_key: str) -> None:
    """WHEN a pasted key has spaces or a line break around it THEN the payload holds the key without them.

    A paste often carries a trailing newline. Saved with it, the key is sent to the provider in a header
    and is rejected, so the whitespace must not reach the credentials file.
    """
    payload: StartProviderSignInPayloadDAO = StartProviderSignInPayloadDAO.model_validate(
        build_start_sign_in_wire(method="api_key", api_key=pasted_key)
    )

    assert payload.api_key == API_KEY_SECRET


@pytest.mark.parametrize("api_key", [None, "", "   \t  "], ids=["missing", "empty", "whitespace"])
def test_start_payload_rejects_api_key_sign_in_when_key_is_missing_or_blank(api_key: Optional[str]) -> None:
    """WHEN an api_key sign-in has no key, an empty key or only whitespace THEN validation fails.

    Rejection happens before any sign-in task starts, so nothing is saved.
    """
    with pytest.raises(ValidationError):
        StartProviderSignInPayloadDAO.model_validate(
            build_start_sign_in_wire(method="api_key", api_key=api_key)
        )


@pytest.mark.parametrize("method", ["browser_authorization", "device_authorization"])
def test_start_payload_rejects_key_when_method_is_not_api_key(method: str) -> None:
    """WHEN a browser or device sign-in carries an API key THEN validation fails.

    A key must never ride an OAuth attempt, so the payload cannot carry one there.
    """
    with pytest.raises(ValidationError):
        StartProviderSignInPayloadDAO.model_validate(
            build_start_sign_in_wire(method=method, api_key=API_KEY_SECRET, provider="openai")
        )


@pytest.mark.parametrize("method", ["browser_authorization", "device_authorization"])
def test_start_payload_accepts_oauth_method_without_key_when_no_key_is_sent(method: str) -> None:
    """WHEN a browser or device sign-in omits the key THEN the payload is accepted with api_key None."""
    payload: StartProviderSignInPayloadDAO = StartProviderSignInPayloadDAO.model_validate(
        build_start_sign_in_wire(method=method, api_key=None, provider="openai")
    )

    assert payload.method == method
    assert payload.api_key is None


@pytest.mark.parametrize(
    "wire_override",
    [{"provider": "unknown_provider"}, {"method": "password_login"}],
    ids=["unknown_provider", "unknown_method"],
)
def test_start_payload_rejects_value_when_provider_or_method_is_undeclared(
    wire_override: dict[str, str],
) -> None:
    """WHEN the provider or method is not declared THEN validation fails."""
    with pytest.raises(ValidationError):
        StartProviderSignInPayloadDAO.model_validate({**build_start_sign_in_wire(), **wire_override})


def test_start_payload_rejects_extra_field_when_field_is_undeclared() -> None:
    """WHEN the wire payload carries an undeclared field THEN validation fails (extra="forbid")."""
    with pytest.raises(ValidationError):
        StartProviderSignInPayloadDAO.model_validate(
            {**build_start_sign_in_wire(), "callback_url": "http://x"}
        )


def test_start_payload_repr_hides_key_when_payload_is_printed() -> None:
    """WHEN the payload is logged or printed THEN its repr and str omit the API key (acceptance A12)."""
    payload: StartProviderSignInPayloadDAO = StartProviderSignInPayloadDAO.model_validate(
        build_start_sign_in_wire(method="api_key", api_key=API_KEY_SECRET)
    )

    assert not leaks_secret_fragment(text=repr(payload), secret=API_KEY_SECRET)
    assert not leaks_secret_fragment(text=str(payload), secret=API_KEY_SECRET)


@pytest.mark.parametrize(
    "wire_override",
    [
        {"method": "browser_authorization"},
        {"api_key": API_KEY_SECRET + "x" * 4096},
        {"callback_url": API_KEY_SECRET},
    ],
    ids=["key_on_browser_method", "oversize_key", "undeclared_field_with_key"],
)
def test_start_payload_error_hides_key_when_validation_fails(wire_override: dict[str, Any]) -> None:
    """WHEN validation rejects a payload carrying a key THEN the error text omits the key (acceptance A12).

    Pydantic echoes rejected input inside its error text by default, so the key would leak
    through any log or traceback that prints the error, or the chained cause of the helper's error.
    """
    wire: dict[str, Any] = {**build_start_sign_in_wire(), **wire_override}

    with pytest.raises(ValidationError) as caught:
        StartProviderSignInPayloadDAO.model_validate(wire)

    assert not leaks_secret_fragment(text=str(caught.value), secret=API_KEY_SECRET)


# ── submit_authorization_response payload ────────────────────────────────────

RESPONSE_SECRET: str = "auth-code-7Hk2Qz9RmV4xLp1Ws8Tn#state-Yb3c"
"""A fake pasted authorization response (``code#state``) used to check the no-leak rule."""


def build_submit_wire(*, authorization_response: str = RESPONSE_SECRET) -> dict[str, Any]:
    """Return a wire-shaped ``submit_authorization_response`` payload with a fresh attempt id.

    Args:
        authorization_response (str): The pasted response on the wire. Defaults to the fake response.

    Returns:
        dict[str, Any]: The payload as the renderer sends it, before validation.
    """
    return {"attempt_id": str(uuid4()), "authorization_response": authorization_response}


def test_submit_payload_keeps_response_as_pasted_when_response_is_text() -> None:
    """WHEN the user pastes a code, code#state or redirect URL THEN the payload keeps it unchanged."""
    payload: SubmitAuthorizationResponsePayloadDAO = SubmitAuthorizationResponsePayloadDAO.model_validate(
        build_submit_wire(authorization_response=RESPONSE_SECRET)
    )

    assert payload.authorization_response == RESPONSE_SECRET


@pytest.mark.parametrize(
    "authorization_response", ["", RESPONSE_SECRET + "x" * 8192], ids=["empty", "oversize"]
)
def test_submit_payload_rejects_response_when_empty_or_oversize(authorization_response: str) -> None:
    """WHEN the pasted response is empty or longer than 8192 characters THEN validation fails."""
    with pytest.raises(ValidationError):
        SubmitAuthorizationResponsePayloadDAO.model_validate(
            build_submit_wire(authorization_response=authorization_response)
        )


def test_submit_payload_error_hides_response_when_response_is_oversize() -> None:
    """WHEN the pasted response is too long THEN the error text omits every fragment of it (A12)."""
    with pytest.raises(ValidationError) as caught:
        SubmitAuthorizationResponsePayloadDAO.model_validate(
            build_submit_wire(authorization_response=RESPONSE_SECRET + "x" * 8192)
        )

    assert not leaks_secret_fragment(text=str(caught.value), secret=RESPONSE_SECRET)


def test_submit_payload_repr_hides_response_when_payload_is_printed() -> None:
    """WHEN the payload is logged or printed THEN its repr and str omit the pasted response (A12)."""
    payload: SubmitAuthorizationResponsePayloadDAO = SubmitAuthorizationResponsePayloadDAO.model_validate(
        build_submit_wire(authorization_response=RESPONSE_SECRET)
    )

    assert not leaks_secret_fragment(text=repr(payload), secret=RESPONSE_SECRET)
    assert not leaks_secret_fragment(text=str(payload), secret=RESPONSE_SECRET)


def test_submit_payload_rejects_extra_field_when_field_is_undeclared() -> None:
    """WHEN the wire payload carries an undeclared field THEN validation fails (extra="forbid")."""
    with pytest.raises(ValidationError):
        SubmitAuthorizationResponsePayloadDAO.model_validate({**build_submit_wire(), "provider": "openai"})


# ── cancel_provider_sign_in payload ──────────────────────────────────────────


def test_cancel_payload_accepts_attempt_id_when_id_is_uuid() -> None:
    """WHEN the renderer cancels an attempt by its id THEN the payload accepts that UUID.

    Cancelling an unknown or finished attempt is a no-op in the service, so the payload only checks shape.
    """
    attempt_id: UUID = uuid4()

    payload: CancelProviderSignInPayloadDAO = CancelProviderSignInPayloadDAO.model_validate(
        {"attempt_id": str(attempt_id)}
    )

    assert payload.attempt_id == attempt_id


def test_cancel_payload_rejects_extra_field_when_field_is_undeclared() -> None:
    """WHEN the wire payload carries an undeclared field THEN validation fails (extra="forbid")."""
    with pytest.raises(ValidationError):
        CancelProviderSignInPayloadDAO.model_validate({"attempt_id": str(uuid4()), "reason": "closed"})
