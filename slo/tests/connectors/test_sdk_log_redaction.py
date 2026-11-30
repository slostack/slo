"""Formatted SDK diagnostics must not disclose stored or provisional secrets."""

from __future__ import annotations

import logging
import sys

import pytest
from mcp.shared.auth import OAuthToken

from src.connectors.mcp.oauth_storage import SqliteMcpTokenStorage
from src.connectors.redactor import SecretRedactor


@pytest.mark.asyncio
async def test_sdk_log_filter_scrubs_traceback_and_cached_exception_after_token_capture() -> None:
    """Format real exception records through the same filter used by MCP authentication."""
    redactor: SecretRedactor = SecretRedactor(extra_raw_secrets=("previous-access-secret",))
    storage: SqliteMcpTokenStorage = SqliteMcpTokenStorage(provisional_buffer={}, redactor=redactor)
    await storage.set_tokens(
        tokens=OAuthToken(
            access_token="provisional-access-secret",
            refresh_token="provisional-refresh-secret",
            token_type="Bearer",
        )
    )
    formatter: logging.Formatter = logging.Formatter()
    for cached in (False, True):
        try:
            raise ValueError("previous-access-secret provisional-refresh-secret")
        except ValueError:
            record: logging.LogRecord = logging.LogRecord(
                name="mcp.client.auth.oauth2",
                level=logging.ERROR,
                pathname=__file__,
                lineno=1,
                msg="provisional-access-secret",
                args=(),
                exc_info=sys.exc_info(),
            )
        if cached:
            formatter.format(record)
        assert redactor.log_filter().filter(record)
        rendered: str = formatter.format(record)
        assert "ValueError" in rendered
        for secret in ("previous-access-secret", "provisional-access-secret", "provisional-refresh-secret"):
            assert secret not in rendered
        assert record.exc_info is None
