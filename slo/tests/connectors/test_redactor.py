"""Behavior contracts for connector secret redaction."""

from __future__ import annotations

import copy
import logging
from typing import Any

from src.connectors.dao import OAuthProviderConfigDAO, ProviderCredentialDAO
from src.connectors.redactor import SecretRedactor


def test_secret_redactor_provisional_overlapping_variants_and_log_filter() -> None:
    """Scrub stored and provisional secrets without mutating payloads or logger state."""
    credential: ProviderCredentialDAO = ProviderCredentialDAO(
        access_token="overlapping-secret-token",
        refresh_token="overlapping-secret-refresh",
        extra_secrets={"nested": '{"password":"nested-secret-value"}'},
    )
    rotated_credential: ProviderCredentialDAO = ProviderCredentialDAO(
        access_token="rotated-access-secret",
        refresh_token="rotated-refresh-secret",
    )
    provider_config: OAuthProviderConfigDAO = OAuthProviderConfigDAO(
        provider_key="test_provider",
        authorize_url="https://idp.example/authorize",
        token_url="https://idp.example/token",
        client_id="client-id",
        client_secret="client-secret-value",
    )
    assert "overlapping-secret-token" not in repr(credential)
    assert "rotated-access-secret" not in repr(rotated_credential)
    assert "client-secret-value" not in repr(provider_config)

    payload: dict[str, Any] = {
        "overlapping-secret-token": ["overlapping-secret-token-suffix", "nested-secret-value"],
        "nested": {"api_hash": "api-hash-secret", "code": "login"},
        "url": "https://example.test/?access_token=overlapping-secret-token",
        "account_label": "rotated-access-secret",
    }
    original_payload: dict[str, Any] = copy.deepcopy(payload)
    redactor: SecretRedactor = SecretRedactor(credentials=(credential, rotated_credential))
    redactor.register_secret(value="short")
    redactor.register_secret(value="login")
    redactor.register_secret(value="client-secret-value")
    redactor.register_secret(value="authorization-code")
    redactor.register_secret(value="code_verifier_secret")
    redactor.register_secret(value="state-secret-value")
    redactor.register_secret(value="api-hash-secret")
    redactor.register_secret(value='quote"secret')
    redactor.register_secret(value="overlapping-secret")
    redactor.register_secret(value="雪-secret")
    redacted_payload: object = redactor.redact_payload(payload=payload)
    assert payload == original_payload
    assert "overlapping-secret-token" not in str(redacted_payload)
    assert "overlapping-secret-token-suffix" not in str(redacted_payload)
    assert "nested-secret-value" not in str(redacted_payload)
    assert "api-hash-secret" not in str(redacted_payload)
    assert "login" not in str(redacted_payload)
    assert redactor.redact_text(text="short overlapping-secret") == "[REDACTED] [REDACTED]"
    assert redactor.redact_text(text=r"escaped \u96ea-secret") == "escaped [REDACTED]"
    assert redactor.redact_text(text="quoted=quote%22secret") == "quoted=[REDACTED]"
    assert redactor.redact_text(text='quoted=quote\\"secret') == "quoted=[REDACTED]"
    assert redactor.redact_text(text="authorization-code") == "[REDACTED]"
    assert redactor.redact_text(text="code_verifier_secret") == "[REDACTED]"
    assert redactor.redact_text(text="state-secret-value") == "[REDACTED]"
    assert redactor.redact_text(text="api-hash-secret") == "[REDACTED]"
    assert redactor.redact_text(text="client-secret-value") == "[REDACTED]"

    records: list[logging.LogRecord] = []
    loggers: tuple[logging.Logger, ...] = (
        logging.getLogger("aiohttp"),
        logging.getLogger("aiohttp.access"),
        logging.getLogger("httpx"),
        logging.getLogger("httpx._client"),
        logging.getLogger("src.connectors.repository"),
    )
    original_levels: tuple[int, ...] = tuple(logger.level for logger in loggers)
    original_propagation: tuple[bool, ...] = tuple(logger.propagate for logger in loggers)
    handlers: tuple[logging.Handler, ...] = tuple(logging.Handler() for _logger in loggers)
    for logger, handler in zip(loggers, handlers):
        handler.emit = lambda record: records.append(record)  # type: ignore[assignment]
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        logger.addHandler(handler)
    try:
        with redactor.activate():
            for logger in loggers:
                logger.debug(
                    "Authorization header %s",
                    "authorization-code" if logger.name == "aiohttp.access" else "overlapping-secret-token",
                    extra={"url": "https://example.test/?access_token=rotated-refresh-secret"},
                )
        assert len(records) == len(loggers)
        assert all("rotated-refresh-secret" not in str(getattr(record, "url", "")) for record in records)
        assert all("authorization-code" not in record.getMessage() for record in records)
        assert all("overlapping-secret-token" not in record.getMessage() for record in records)
        assert all(record.args == () for record in records)
    finally:
        for logger, handler, original_level, propagate in zip(
            loggers, handlers, original_levels, original_propagation
        ):
            logger.removeHandler(handler)
            logger.setLevel(original_level)
            logger.propagate = propagate
    try:
        raise ValueError("client-secret-value")
    except ValueError as root_exception:
        try:
            raise RuntimeError("short") from root_exception
        except RuntimeError as chained_exception:
            safe_exception: str = redactor.redact_exception(exc=chained_exception)
    assert "client-secret-value" not in safe_exception
    assert "short" not in safe_exception
