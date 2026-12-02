"""Typed, secret-safe errors for connector configuration and lifecycle operations."""

from __future__ import annotations

from typing import Optional


class ConnectorError(Exception):
    """Base error carrying only a safe domain code and native-close certainty."""

    __slots__ = ("error_code", "native_close_confirmed")

    def __init__(self, error_code: Optional[str] = None, *, native_close_confirmed: bool = True) -> None:
        """Create an error whose message contains only its non-secret error code.

        Args:
            error_code (Optional[str]): Safe domain error code. Defaults to ``None``.
            native_close_confirmed (bool): Whether a native session is confirmed closed. Defaults to ``True``.
        """
        self.error_code: Optional[str] = error_code
        self.native_close_confirmed: bool = native_close_confirmed
        super().__init__(error_code)


class UnknownConnectorError(ConnectorError):
    """Raise when a connector identifier has no built-in or persisted adapter."""

    __slots__ = ()


class UnknownConnectorActionError(ConnectorError):
    """Raise when a connector does not declare the requested action."""

    __slots__ = ()


class ConnectorConfigError(ConnectorError):
    """Raise when connector configuration or a persisted contract is invalid."""

    __slots__ = ()


class ConnectorAuthError(ConnectorError):
    """Raise when connector authentication is rejected or cannot be validated."""

    __slots__ = ()


class ConnectorReauthRequiredError(ConnectorAuthError):
    """Raise when a connection's credentials require user reauthentication."""

    __slots__ = ()


class ConnectorReauthRequiredAfterPartialWriteError(ConnectorReauthRequiredError):
    """Report credential rejection after an adapter has verified a committed mutation step."""

    def __init__(
        self,
        error_code: str,
        *,
        reconciliation_ids: dict[str, str],
        verification_hint: str,
    ) -> None:
        """Carry confirmed partial-effect evidence from an adapter to the shared audit owner.

        Args:
            error_code (str): Safe credential rejection code.
            reconciliation_ids (dict[str, str]): Handles from the acknowledged mutation.
            verification_hint (str): Recovery guidance; the service redacts it before exposure.
        """
        super().__init__(error_code)
        self.reconciliation_ids: dict[str, str] = dict(reconciliation_ids)
        self.verification_hint: str = verification_hint


class ConnectorScopeError(ConnectorError):
    """Raise when granted provider scopes do not cover a connector operation."""

    __slots__ = ()


class ConnectorPolicyDeniedError(ConnectorError):
    """Raise when connector policy denies an action before confirmation."""

    __slots__ = ()


class ConnectorConfirmationDeniedError(ConnectorError):
    """Raise when a required action confirmation is refused or unavailable."""

    __slots__ = ()


class ConnectorConfirmationOversizedError(ConnectorError):
    """Raise when a confirmation preview exceeds its fixed character cap."""

    __slots__ = ("connector_id", "action_id", "total_chars", "cap_chars")

    def __init__(self, *, connector_id: str, action_id: str, total_chars: int, cap_chars: int) -> None:
        """Build the safe oversized-preview error without including preview contents.

        Args:
            connector_id (str): Connector whose preview exceeded the cap.
            action_id (str): Action whose preview exceeded the cap.
            total_chars (int): Preview character count.
            cap_chars (int): Maximum permitted preview character count.
        """
        self.connector_id: str = connector_id
        self.action_id: str = action_id
        self.total_chars: int = total_chars
        self.cap_chars: int = cap_chars
        super().__init__("confirmation_preview_oversized")


class ConnectorStaleAuthorizationError(ConnectorError):
    """Raise when committed authorization versions no longer match an operation."""

    __slots__ = ()


class ConnectorDisabledError(ConnectorError):
    """Raise when an experimental connector is disabled or risk acknowledgement is absent."""

    __slots__ = ()


class ConnectorBlockedDecisionError(ConnectorError):
    """Raise when an unresolved product decision blocks a connector."""

    __slots__ = ()


class ConnectorModeMismatchError(ConnectorError):
    """Raise when a shared provider connection cannot use a requested auth method."""

    __slots__ = ()


class ConnectorSharedAccountError(ConnectorError):
    """Raise when remote revocation would affect sibling connector bindings."""

    __slots__ = ("connector_id", "provider_key", "sibling_connectors")

    def __init__(self, *, connector_id: str, provider_key: str, sibling_connectors: tuple[str, ...]) -> None:
        """Describe sibling bindings without disclosing credential material.

        Args:
            connector_id (str): Binding requested for revocation.
            provider_key (str): Shared provider connection key.
            sibling_connectors (tuple[str, ...]): Other bindings using that connection.
        """
        self.connector_id: str = connector_id
        self.provider_key: str = provider_key
        self.sibling_connectors: tuple[str, ...] = sibling_connectors
        super().__init__("shared_account_requires_revoke_shared")


class ConnectorNotConnectedError(ConnectorError):
    """Raise when a requested connector has no persisted active binding."""

    __slots__ = ()


class ConnectorBusyError(ConnectorError):
    """Raise when a connector lock or native session cannot be acquired safely."""

    __slots__ = ()


class ConnectorSecurityError(ConnectorError):
    """Raise when a path, lock, config value or lease violates a security invariant."""

    __slots__ = ()


class ConnectorRevokeUnsupportedError(ConnectorError):
    """Raise when the adapter does not support remote provider-token revocation."""

    __slots__ = ()


class ConnectorTransportError(ConnectorError):
    """Raise when a connector's third-party transport fails without safe completion proof."""

    __slots__ = ()


class ConnectorUncertainWriteError(ConnectorTransportError):
    """Raise when a remote write may have succeeded but its outcome is unknown."""

    __slots__ = ()
