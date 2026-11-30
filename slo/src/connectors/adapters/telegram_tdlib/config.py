"""Telegram TDLib connector configuration and the single owner of session-key encoding."""

from __future__ import annotations

import base64
import re
from pathlib import Path
from typing import Final, Optional

import pydantic
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from config.cfg import cfg
from src.connectors.errors import ConnectorConfigError, ConnectorSecurityError

API_ID_ENV_VAR: Final[str] = "SLO_TELEGRAM_TDLIB_API_ID"
API_HASH_ENV_VAR: Final[str] = "SLO_TELEGRAM_TDLIB_API_HASH"
API_ID_ALIAS_ENV_VAR: Final[str] = "SLO_TELEGRAM_APP_ID"
API_HASH_ALIAS_ENV_VAR: Final[str] = "SLO_TELEGRAM_API_HASH"
LIBRARY_PATH_ENV_VAR: Final[str] = "SLO_TELEGRAM_TDLIB_LIBRARY_PATH"
_TDLIB_SESSION_KEY_HEX_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_API_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[1-9][0-9]{0,9}$")


def _read_credential_env_var(*, canonical_env_var: str, alias_env_var: str) -> tuple[Optional[str], str]:
    """Read a canonical credential key before its operator alias, treating empty values as absent.

    Args:
        canonical_env_var (str): Established connector key, also used for missing-key errors.
        alias_env_var (str): Operator-exported fallback key.

    Returns:
        tuple[Optional[str], str]: Selected value and its key, or no value and the canonical key.
    """
    canonical_value: Optional[str] = cfg(canonical_env_var)
    if canonical_value:
        return canonical_value, canonical_env_var
    alias_value: Optional[str] = cfg(alias_env_var)
    if alias_value:
        return alias_value, alias_env_var
    return None, canonical_env_var


class TdlibSessionKeyCodec:
    """Single owner for Telegram 32-byte hex session_key validation and TDLib base64 wire encoding."""

    @staticmethod
    def validate_session_key_hex(*, session_key: Optional[str]) -> str:
        """Require exactly 64 lowercase hex characters.

        Args:
            session_key (Optional[str]): Plaintext session key read from ``provider_credentials``.

        Returns:
            str: The unchanged validated session key.

        Raises:
            ConnectorSecurityError: The key is absent or not 64 lowercase hex characters.
        """
        if not isinstance(session_key, str) or not _TDLIB_SESSION_KEY_HEX_RE.fullmatch(session_key):
            raise ConnectorSecurityError("invalid_tdlib_session_key")
        return session_key

    @staticmethod
    def encode_tdlib_db_key_base64(*, session_key: str) -> str:
        """Decode the 64-char hex key to 32 raw bytes and return TDLib's 44-char base64 DB key.

        Args:
            session_key (str): Validated 64-char lowercase hex session key.

        Returns:
            str: Base64 ``database_encryption_key`` for ``checkDatabaseEncryptionKey``.

        Raises:
            ConnectorSecurityError: The key is not a valid session key.
        """
        validated_session_key: str = TdlibSessionKeyCodec.validate_session_key_hex(session_key=session_key)
        return base64.b64encode(bytes.fromhex(validated_session_key)).decode("ascii")


class TelegramTdlibConfigDAO(BaseModel):
    """Runtime TDLib application credentials and optional library path, read from env at call time."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    api_id: StrictInt = Field(ge=1, le=2_147_483_647, description="Telegram application api_id.")
    api_hash: str = Field(
        pattern=r"^[0-9a-fA-F]{32}$", repr=False, description="Telegram application api_hash; never logged."
    )
    library_path: Optional[Path] = Field(
        default=None, description="Explicit libtdjson path, or platform discovery when absent."
    )

    @field_validator("library_path")
    @classmethod
    def _validate_explicit_library_path(cls, value: Optional[Path]) -> Optional[Path]:
        """Require an explicit library path to reference an existing regular file."""
        if value is not None and not value.is_file():
            raise ValueError("library path must reference an existing regular file")
        return value

    @classmethod
    def from_env(cls) -> "TelegramTdlibConfigDAO":
        """Read canonical TDLib credentials with per-setting operator aliases as fallbacks.

        WHO: ``TelegramTdlibConnectorAdapter`` calls this before any native or interactive work.

        Returns:
            TelegramTdlibConfigDAO: Validated application credentials and optional library path.

        Raises:
            ConnectorConfigError: A credential is missing or invalid; errors name only its selected key,
                while missing credentials retain their canonical key error code.
        """
        raw_api_id, api_id_env_var = _read_credential_env_var(
            canonical_env_var=API_ID_ENV_VAR,
            alias_env_var=API_ID_ALIAS_ENV_VAR,
        )
        raw_api_hash, api_hash_env_var = _read_credential_env_var(
            canonical_env_var=API_HASH_ENV_VAR,
            alias_env_var=API_HASH_ALIAS_ENV_VAR,
        )
        raw_library_path: Optional[str] = cfg(LIBRARY_PATH_ENV_VAR)
        if not raw_api_id:
            raise ConnectorConfigError(f"missing_{API_ID_ENV_VAR}")
        if not raw_api_hash:
            raise ConnectorConfigError(f"missing_{API_HASH_ENV_VAR}")
        if not _API_ID_RE.fullmatch(raw_api_id):
            raise ConnectorConfigError(f"invalid_{api_id_env_var}")
        try:
            return cls(
                api_id=int(raw_api_id),
                api_hash=raw_api_hash,
                library_path=Path(raw_library_path) if raw_library_path else None,
            )
        except pydantic.ValidationError as error:
            invalid_field_name: str = str(error.errors()[0]["loc"][0])
            invalid_env_var: str = {
                "api_id": api_id_env_var,
                "api_hash": api_hash_env_var,
                "library_path": LIBRARY_PATH_ENV_VAR,
            }[invalid_field_name]
            raise ConnectorConfigError(f"invalid_{invalid_env_var}") from None
