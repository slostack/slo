"""In-memory provisional and admitted read-only storage for the MCP SDK OAuth boundary."""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Optional

from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from src.connectors.dao import ProviderCredentialDAO
from src.connectors.errors import ConnectorConfigError, ConnectorSecurityError
from src.connectors.redactor import SecretRedactor

_MCP_OAUTH_TOKENS_KEY: str = "mcp_oauth_tokens_json"
_MCP_CLIENT_INFO_KEY: str = "mcp_client_info_json"


class SqliteMcpTokenStorage:
    """Implement the MCP SDK token protocol without owning persistence.

    Provisional authentication reads and writes a caller-owned memory buffer only.
    Runtime reads derive from the credential already admitted by ConnectorService; SDK
    writes are always refused so token rotation remains owned by ConnectorTokenRefresher.
    """

    def __init__(
        self,
        *,
        provisional_buffer: Optional[MutableMapping[str, str]] = None,
        credential: Optional[ProviderCredentialDAO] = None,
        redactor: Optional[SecretRedactor] = None,
    ) -> None:
        """Capture either provisional memory or one committed credential snapshot.

        Args:
            provisional_buffer (Optional[MutableMapping[str, str]]): In-memory DCR buffer
                supplied only during authentication. Defaults to None.
            credential (Optional[ProviderCredentialDAO]): Credential admitted for runtime
                reads. Defaults to None.
            redactor (Optional[SecretRedactor]): Operation-owned secret capture target.
                Defaults to None.

        Raises:
            ValueError: Both provisional and committed modes were supplied.
        """
        if provisional_buffer is not None and credential is not None:
            raise ValueError("Choose provisional or admitted token storage")
        self._provisional_buffer: Optional[MutableMapping[str, str]] = provisional_buffer
        self._credential: Optional[ProviderCredentialDAO] = credential
        self._redactor: Optional[SecretRedactor] = redactor

    async def get_tokens(self) -> Optional[OAuthToken]:
        """Return provisional or committed OAuth tokens without disk access."""
        serialized_tokens: Optional[str] = self._read_serialized_value(key=_MCP_OAUTH_TOKENS_KEY)
        if serialized_tokens is None:
            if self._credential is None or self._credential.access_token is None:
                return None
            return OAuthToken(
                access_token=self._credential.access_token,
                refresh_token=self._credential.refresh_token,
                token_type="Bearer",
            )
        try:
            return OAuthToken.model_validate_json(serialized_tokens)
        except Exception:
            raise ConnectorConfigError("mcp_oauth_tokens_invalid") from None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        """Capture and store provisional OAuth tokens, or refuse all runtime SDK writes.

        The signature is positional-or-keyword because the MCP SDK ``TokenStorage`` protocol calls
        ``storage.set_tokens(token_response)`` positionally.

        Args:
            tokens (OAuthToken): Tokens returned by the SDK's code or refresh exchange.

        Raises:
            ConnectorSecurityError: Runtime (admitted, read-only) storage was asked to write.
        """
        self._ensure_provisional_mode()
        self._capture_token_secrets(tokens=tokens)
        serialized_tokens: str = tokens.model_dump_json(exclude_none=True)
        self._write_provisional_value(key=_MCP_OAUTH_TOKENS_KEY, value=serialized_tokens)

    async def get_client_info(self) -> Optional[OAuthClientInformationFull]:
        """Return provisional or committed dynamic-client registration metadata."""
        serialized_client_info: Optional[str] = self._read_serialized_value(key=_MCP_CLIENT_INFO_KEY)
        if serialized_client_info is None:
            return self._admitted_client_information()
        try:
            return OAuthClientInformationFull.model_validate_json(serialized_client_info)
        except Exception:
            raise ConnectorConfigError("mcp_client_info_invalid") from None

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        """Capture provisional DCR secrets before retaining metadata only in memory.

        Positional-or-keyword to match the MCP SDK ``TokenStorage`` protocol.

        Args:
            client_info (OAuthClientInformationFull): Dynamic client registration result.

        Raises:
            ConnectorSecurityError: Runtime (admitted, read-only) storage was asked to write.
        """
        self._ensure_provisional_mode()
        self._capture_client_secrets(client_info=client_info)
        serialized_client_info: str = client_info.model_dump_json(exclude_none=True)
        self._write_provisional_value(key=_MCP_CLIENT_INFO_KEY, value=serialized_client_info)

    def _read_serialized_value(self, *, key: str) -> Optional[str]:
        """Read one OAuth SDK shape from the provisional buffer when enabled."""
        if self._provisional_buffer is None:
            return None
        return self._provisional_buffer.get(key)

    def _admitted_client_information(self) -> Optional[OAuthClientInformationFull]:
        """Decode admitted DCR metadata from the credential's bounded extra-secret map."""
        if self._credential is None:
            return None
        serialized_client_info: Optional[str] = self._credential.extra_secrets.get(_MCP_CLIENT_INFO_KEY)
        if serialized_client_info is None:
            return None
        try:
            return OAuthClientInformationFull.model_validate_json(serialized_client_info)
        except Exception:
            raise ConnectorConfigError("mcp_client_info_invalid") from None

    def _ensure_provisional_mode(self) -> None:
        """Reject OAuth SDK storage mutation outside the authentication memory buffer."""
        if self._provisional_buffer is None:
            raise ConnectorSecurityError("mcp_token_storage_read_only_at_runtime")

    def _capture_token_secrets(self, *, tokens: OAuthToken) -> None:
        """Register provisional access and refresh values before serialization or validation."""
        for secret in (tokens.access_token, tokens.refresh_token):
            self._capture_secret(value=secret)

    def _capture_client_secrets(self, *, client_info: OAuthClientInformationFull) -> None:
        """Register provisional OAuth client credentials before retaining DCR metadata."""
        self._capture_secret(value=client_info.client_id)
        self._capture_secret(value=client_info.client_secret)

    def _capture_secret(self, *, value: Optional[str]) -> None:
        """Send a present provisional secret to the operation-scoped redactor."""
        if value is not None and self._redactor is not None:
            self._redactor.register_secret(value=value)

    def _write_provisional_value(self, *, key: str, value: str) -> None:
        """Store serialized OAuth state only in the buffer owned by authentication."""
        if self._provisional_buffer is None:
            raise ConnectorSecurityError("mcp_token_storage_read_only_at_runtime")
        self._provisional_buffer[key] = value
