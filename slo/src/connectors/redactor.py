"""Operation-scoped redaction for connector credentials and provisional authentication secrets."""

from __future__ import annotations

import contextvars
import json
import logging
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from typing import Iterator, Optional
from urllib.parse import quote

from pydantic import BaseModel

from src.connectors.dao import ProviderCredentialDAO
from src.connectors.errors import ConnectorError

_active_redactor: contextvars.ContextVar[Optional["SecretRedactor"]] = contextvars.ContextVar(
    "active_connector_secret_redactor", default=None
)


class _SecretRedactingLogFilter(logging.Filter):
    """Rewrite one logger record using the active operation's secret set."""

    def __init__(self, *, redactor: "SecretRedactor") -> None:
        """Bind the record filter to one operation-owned redactor."""
        super().__init__()
        self._redactor: SecretRedactor = redactor

    def filter(self, record: logging.LogRecord) -> bool:
        """Replace formatted secrets before any handler emits the record."""
        record.msg = self._redactor.redact_text(text=record.getMessage())
        record.args = ()
        self._redact_exception_record(record=record)
        for attribute_name in ("url", "path", "request", "response", "headers", "params", "data", "body"):
            attribute_value: object = getattr(record, attribute_name, None)
            if attribute_value is not None:
                setattr(record, attribute_name, self._redactor.redact_payload(payload=attribute_value))
        return True

    def _redact_exception_record(self, *, record: logging.LogRecord) -> None:
        """Replace raw traceback ownership with safe text before downstream formatters run.

        Logging formatters cache exception text on the shared record. Scrub both
        fresh and already-formatted records, then drop the raw exception tuple so
        another handler cannot regenerate an unsafe traceback.
        """
        exception_text: Optional[str] = record.exc_text
        if exception_text is None and record.exc_info is not None:
            exception_text = logging.Formatter().formatException(record.exc_info)
        if exception_text is not None:
            record.exc_text = self._redactor.redact_text(text=exception_text)
        record.exc_info = None
        if record.stack_info is not None:
            record.stack_info = self._redactor.redact_text(text=record.stack_info)


class SecretRedactor:
    """Scrub credential and authentication-only secret variants from connector-owned surfaces."""

    def __init__(
        self,
        *,
        credentials: Sequence[ProviderCredentialDAO] = (),
        extra_raw_secrets: Sequence[str] = (),
    ) -> None:
        """Build a redactor from stored credentials and provisional raw secrets.

        Args:
            credentials (Sequence[ProviderCredentialDAO], optional): Stored credentials to scrub. Defaults to ``()``.
            extra_raw_secrets (Sequence[str], optional): Provisional secrets to scrub. Defaults to ``()``.
        """
        self._secret_values: set[str] = set()
        self._secret_variants: tuple[str, ...] = ()
        for credential in credentials:
            self._register_credential_secrets(credential=credential)
        for secret in extra_raw_secrets:
            self.register_secret(value=secret)

    @classmethod
    def active(cls) -> Optional["SecretRedactor"]:
        """Return the redactor installed for the current operation, if any."""
        return _active_redactor.get()

    def register_secret(self, *, value: str) -> None:
        """Register one provisional secret before it reaches logs or validation errors."""
        if len(value) < 4:
            return
        self._secret_values.add(value)
        self._secret_variants = tuple(
            sorted(
                {
                    variant
                    for secret in self._secret_values
                    for variant in self._build_secret_variants(secret=secret)
                },
                key=lambda variant: (-len(variant), variant),
            )
        )

    def redact_text(self, *, text: str) -> str:
        """Replace literal, URL-encoded and JSON-escaped secret variants in text."""
        redacted_text: str = text
        for secret_variant in self._secret_variants:
            redacted_text = redacted_text.replace(secret_variant, "[REDACTED]")
        return redacted_text

    def redact_payload(self, *, payload: object) -> object:
        """Return a recursively redacted copy without mutating the supplied payload."""
        if isinstance(payload, str):
            return self.redact_text(text=payload)
        if isinstance(payload, dict):
            return {
                self.redact_text(text=key) if isinstance(key, str) else key: self.redact_payload(
                    payload=value
                )
                for key, value in payload.items()
            }
        if isinstance(payload, list):
            return [self.redact_payload(payload=value) for value in payload]
        if isinstance(payload, tuple):
            return tuple(self.redact_payload(payload=value) for value in payload)
        if isinstance(payload, BaseModel):
            return self.redact_payload(payload=payload.model_dump(mode="python"))
        if hasattr(payload, "__dict__") and payload.__class__.__module__.startswith(("mcp", "langchain")):
            return self.redact_payload(payload=vars(payload))
        return payload

    def redact_exception(self, *, exc: BaseException) -> str:
        """Format an exception chain with safe type names and redacted messages."""
        exception_summaries: list[str] = []
        visited_exceptions: set[int] = set()
        current_exception: Optional[BaseException] = exc
        while current_exception is not None and id(current_exception) not in visited_exceptions:
            visited_exceptions.add(id(current_exception))
            exception_type: str = type(current_exception).__name__
            exception_message: str = self.redact_text(text=str(current_exception))
            exception_summaries.append(
                f"{exception_type}: {exception_message}" if exception_message else exception_type
            )
            current_exception = current_exception.__cause__ or current_exception.__context__
        return " <- ".join(exception_summaries)

    def redact_connector_error(self, *, error: ConnectorError) -> ConnectorError:
        """Scrub a typed connector error in place, preserving its class and recovery metadata.

        Args:
            error (ConnectorError): Error about to cross an audit, log or caller boundary.

        Returns:
            ConnectorError: The same instance with redacted code, args and recovery handles.
        """
        safe_error_code: Optional[str] = self.redact_text(text=error.error_code or "") or None
        error.error_code = safe_error_code
        error.args = (safe_error_code,) if safe_error_code is not None else ()
        reconciliation_ids: object = getattr(error, "reconciliation_ids", None)
        if isinstance(reconciliation_ids, dict):
            setattr(error, "reconciliation_ids", self.redact_payload(payload=reconciliation_ids))
        for attribute_name in ("client_message_id", "verification_hint"):
            attribute_value: object = getattr(error, attribute_name, None)
            if isinstance(attribute_value, str):
                setattr(error, attribute_name, self.redact_text(text=attribute_value))
        return error

    def log_filter(self) -> logging.Filter:
        """Build a distinct logger filter for this operation's lifetime."""
        return _SecretRedactingLogFilter(redactor=self)

    @contextmanager
    def activate(self) -> Iterator["SecretRedactor"]:
        """Install this redactor in context and connector/HTTP loggers until exit."""
        redactor_token: contextvars.Token[Optional[SecretRedactor]] = _active_redactor.set(self)
        logger_prefixes: tuple[str, ...] = ("src.connectors", "aiohttp", "httpx")
        logger_names: set[str] = set(logger_prefixes)
        logger_names.update(
            logger.name
            for logger in logging.Logger.manager.loggerDict.values()
            if isinstance(logger, logging.Logger)
            and any(logger.name.startswith(f"{prefix}.") for prefix in logger_prefixes)
        )
        loggers: tuple[logging.Logger, ...] = tuple(
            logging.getLogger(logger_name) for logger_name in sorted(logger_names)
        )
        log_filters: tuple[logging.Filter, ...] = tuple(self.log_filter() for _ in loggers)
        root_handlers: tuple[logging.Handler, ...] = tuple(logging.getLogger().handlers)
        handler_filters: tuple[logging.Filter, ...] = tuple(self.log_filter() for _ in root_handlers)
        for logger, log_filter in zip(loggers, log_filters):
            logger.addFilter(log_filter)
        for root_handler, log_filter in zip(root_handlers, handler_filters):
            root_handler.addFilter(log_filter)
        try:
            yield self
        finally:
            for logger, log_filter in zip(loggers, log_filters):
                logger.removeFilter(log_filter)
            for root_handler, log_filter in zip(root_handlers, handler_filters):
                root_handler.removeFilter(log_filter)
            _active_redactor.reset(redactor_token)

    def _register_credential_secrets(self, *, credential: ProviderCredentialDAO) -> None:
        """Register stored secret fields and recursively decoded extra-secret JSON."""
        secret_values: list[str] = [
            value
            for value in (credential.access_token, credential.refresh_token, credential.session_key)
            if value is not None
        ]
        secret_values.extend(credential.extra_secrets.values())
        for secret_value in secret_values:
            self.register_secret(value=secret_value)
            self._register_nested_json_secrets(value=secret_value)

    def _register_nested_json_secrets(self, *, value: str) -> None:
        """Decode JSON strings in extra secrets and register each nested string value."""
        try:
            decoded_value: object = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return
        for nested_secret in self._secret_strings(payload=decoded_value):
            self.register_secret(value=nested_secret)

    @classmethod
    def _secret_strings(cls, *, payload: object) -> list[str]:
        """Collect string values recursively from nested JSON secret objects."""
        if isinstance(payload, str):
            return [payload]
        if isinstance(payload, dict):
            return [secret for value in payload.values() for secret in cls._secret_strings(payload=value)]
        if isinstance(payload, (list, tuple)):
            return [secret for value in payload for secret in cls._secret_strings(payload=value)]
        return []

    @staticmethod
    def _build_secret_variants(*, secret: str) -> tuple[str, ...]:
        """Build literal, URL-encoded and JSON-escaped spellings of one secret."""
        encoded_secret: str = quote(secret, safe="")
        json_escaped_secret: str = json.dumps(secret)[1:-1]
        return tuple({secret, encoded_secret, json_escaped_secret})
