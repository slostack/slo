"""Single-flight proactive refresh for connector provider credentials."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Optional

from src.connectors.dao import (
    ConnectorAuthMethod,
    ConnectorBindingDAO,
    ConnectorExecutionContextDAO,
    ConnectorStatus,
    ProviderConnectionDAO,
    ProviderCredentialDAO,
    RefreshResultDAO,
)
from src.connectors.errors import (
    ConnectorError,
    ConnectorNotConnectedError,
    ConnectorReauthRequiredError,
    ConnectorStaleAuthorizationError,
    ConnectorTransportError,
)
from src.connectors.locks import ConnectorLockManager
from src.connectors.protocol import ConnectorAdapter
from src.connectors.redactor import SecretRedactor
from src.connectors.repository import ConnectorMetadataRepository

_EXPIRY_BUFFER: timedelta = timedelta(seconds=60)
# Credentials the provider validates in place; they have no refresh token or new generation to publish.
_STATIC_CREDENTIAL_AUTH_METHODS: frozenset[ConnectorAuthMethod] = frozenset(
    {ConnectorAuthMethod.TDLIB_PHONE, ConnectorAuthMethod.API_TOKEN}
)


class ConnectorTokenRefresher:
    """Refresh a stale credential once across coroutines and processes, then publish by CAS."""

    def __init__(
        self,
        *,
        repository: ConnectorMetadataRepository,
        lock_manager: ConnectorLockManager,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        """Bind the real repository, lock owner and injectable UTC clock."""
        self._repository: ConnectorMetadataRepository = repository
        self._lock_manager: ConnectorLockManager = lock_manager
        self._clock: Callable[[], datetime] = clock

    async def refresh_if_stale(
        self,
        *,
        connection_id: str,
        binding: ConnectorBindingDAO,
        adapter: ConnectorAdapter,
        force: bool = False,
    ) -> ProviderCredentialDAO:
        """Refresh expired credentials and atomically publish matching generations.

        WHO: ConnectorService calls this for the explicit refresh operation and adapter runtime needs.
        WHEN: Before an operation that needs a connection's credentials.
        DATA FLOW: Holds refresh EX during third-party refresh, then lifecycle EX only during SQLite CAS.
        LIFETIME: The refresh lock ends on success, provider failure or cancellation after adapter settlement.

        Args:
            connection_id (str): Active connection whose credential may need refresh.
            binding (ConnectorBindingDAO): Binding that must remain attached to this connection.
            adapter (ConnectorAdapter): Provider adapter used for external token refresh.
            force (bool, optional): Refresh even when the token is not stale. Defaults to ``False``.

        Returns:
            ProviderCredentialDAO: Persisted credential generation after refresh or fast-path read.

        Raises:
            ConnectorNotConnectedError: The connection or credential is missing.
            ConnectorReauthRequiredError: The connection or refresh token requires user reauthentication.
            ConnectorStaleAuthorizationError: The connector binding or observed generation changed.
            ConnectorTransportError: The provider's refresh transport failed.
            asyncio.CancelledError: Refresh cancellation is re-raised after lock and worker settlement.
        """
        connection, credential = await self._read_connection_and_credential(connection_id=connection_id)
        self._ensure_connection_refreshable(connection=connection, credential=credential)
        if not force and self._is_credential_fresh(connection_expires_at=connection.expires_at):
            return credential
        async with self._lock_manager.refresh_lock(connection_id=connection_id):
            connection, credential, current_binding = await self._read_bound_connection_state(
                connection_id=connection_id,
                connector_id=binding.connector_id,
            )
            self._ensure_connection_refreshable(connection=connection, credential=credential)
            if not force and self._is_credential_fresh(connection_expires_at=connection.expires_at):
                return credential
            if connection.auth_method in _STATIC_CREDENTIAL_AUTH_METHODS:
                await self._validate_static_credential(
                    adapter=adapter,
                    connection=connection,
                    binding=current_binding,
                    credential=credential,
                )
                return credential
            if credential.refresh_token is None:
                await self._mark_reauthentication_required(
                    connection_id=connection_id,
                    security_version=connection.security_version,
                    credential_version=connection.credential_version,
                    error_code="missing_refresh_token",
                )
                raise ConnectorReauthRequiredError("missing_refresh_token")
            redactor: SecretRedactor = SecretRedactor(credentials=[credential])
            try:
                with redactor.activate():
                    refresh_result: RefreshResultDAO = await adapter.refresh(
                        context=ConnectorExecutionContextDAO(
                            connection=connection,
                            binding=current_binding,
                            credential=credential,
                        )
                    )
                    return await self._publish_refreshed_credential_cas(
                        connection=connection,
                        credential=credential,
                        refresh_result=refresh_result,
                    )
            except ConnectorReauthRequiredError as error:
                await self._mark_reauthentication_required(
                    connection_id=connection_id,
                    security_version=connection.security_version,
                    credential_version=connection.credential_version,
                    error_code="invalid_grant",
                )
                raise redactor.redact_connector_error(error=error) from None
            except ConnectorTransportError as error:
                await self._record_refresh_transport_error(
                    connection_id=connection_id,
                    security_version=connection.security_version,
                    credential_version=connection.credential_version,
                )
                raise redactor.redact_connector_error(error=error) from None
            except ConnectorError as error:
                raise redactor.redact_connector_error(error=error) from None

    async def _validate_static_credential(
        self,
        *,
        adapter: ConnectorAdapter,
        connection: ProviderConnectionDAO,
        binding: ConnectorBindingDAO,
        credential: ProviderCredentialDAO,
    ) -> None:
        """Ask the adapter to validate a static credential and mark reauthentication when it is rejected.

        Args:
            adapter (ConnectorAdapter): Provider adapter that validates the stored credential.
            connection (ProviderConnectionDAO): Connection generation observed under the refresh lock.
            binding (ConnectorBindingDAO): Binding that still points at ``connection``.
            credential (ProviderCredentialDAO): Stored credential; it is never rewritten here.

        Raises:
            ConnectorReauthRequiredError: The provider rejected the credential; the connection is marked.
            ConnectorError: Any other redacted adapter failure.
        """
        redactor: SecretRedactor = SecretRedactor(credentials=[credential])
        try:
            with redactor.activate():
                await adapter.refresh(
                    context=ConnectorExecutionContextDAO(
                        connection=connection,
                        binding=binding,
                        credential=credential,
                    )
                )
        except ConnectorReauthRequiredError as error:
            await self._mark_reauthentication_required(
                connection_id=connection.connection_id,
                security_version=connection.security_version,
                credential_version=connection.credential_version,
                error_code="invalid_grant",
            )
            raise redactor.redact_connector_error(error=error) from None
        except ConnectorError as error:
            raise redactor.redact_connector_error(error=error) from None

    async def _read_connection_and_credential(
        self, *, connection_id: str
    ) -> tuple[ProviderConnectionDAO, ProviderCredentialDAO]:
        """Read one committed connection and its credential as an atomic pair."""
        connection, credential = await self._repository.find_connection_and_credential_atomic(
            connection_id=connection_id
        )
        if connection is None or credential is None:
            raise ConnectorNotConnectedError("connection_not_connected")
        return connection, credential

    async def _read_bound_connection_state(
        self, *, connection_id: str, connector_id: str
    ) -> tuple[ProviderConnectionDAO, ProviderCredentialDAO, ConnectorBindingDAO]:
        """Re-read a connection generation and ensure its binding still points to it."""
        connection, credential = await self._read_connection_and_credential(connection_id=connection_id)
        current_binding: Optional[ConnectorBindingDAO] = await self._repository.find_binding(
            connector_id=connector_id
        )
        if current_binding is None or current_binding.connection_id != connection_id:
            raise ConnectorStaleAuthorizationError("binding_changed_during_refresh")
        return connection, credential, current_binding

    def _ensure_connection_refreshable(
        self, *, connection: ProviderConnectionDAO, credential: ProviderCredentialDAO
    ) -> None:
        """Reject non-connected or mismatched generations before provider I/O."""
        if connection.status is not ConnectorStatus.CONNECTED:
            raise ConnectorReauthRequiredError("connection_requires_reauthentication")
        if credential.credential_version != connection.credential_version:
            raise ConnectorStaleAuthorizationError("credential_version_mismatch")

    def _is_credential_fresh(self, *, connection_expires_at: Optional[datetime]) -> bool:
        """Return whether an optional expiry remains outside the refresh safety buffer."""
        return connection_expires_at is None or connection_expires_at > self._clock() + _EXPIRY_BUFFER

    async def _publish_refreshed_credential_cas(
        self,
        *,
        connection: ProviderConnectionDAO,
        credential: ProviderCredentialDAO,
        refresh_result: RefreshResultDAO,
    ) -> ProviderCredentialDAO:
        """Preserve omitted refresh tokens and commit changed provider facts under lifecycle EX."""
        merged_credential: ProviderCredentialDAO = refresh_result.credential
        if merged_credential.refresh_token is None:
            merged_credential = merged_credential.model_copy(
                update={"refresh_token": credential.refresh_token}
            )
        granted_scopes: tuple[str, ...] = (
            connection.granted_scopes
            if refresh_result.granted_scopes is None
            else tuple(sorted(set(refresh_result.granted_scopes)))
        )
        security_changed: bool = (
            granted_scopes != connection.granted_scopes
            or (
                refresh_result.account_subject is not None
                and refresh_result.account_subject != connection.account_subject
            )
            or (
                refresh_result.account_label is not None
                and refresh_result.account_label != connection.account_label
            )
        )
        redactor: SecretRedactor = SecretRedactor(credentials=[credential, merged_credential])
        account_label: Optional[str] = (
            redactor.redact_text(text=refresh_result.account_label)
            if refresh_result.account_label is not None
            else None
        )
        async with self._lock_manager.lifecycle_lock(connection_id=connection.connection_id, exclusive=True):
            return await self._repository.commit_refresh_cas(
                connection_id=connection.connection_id,
                expected_security_version=connection.security_version,
                expected_credential_version=connection.credential_version,
                credential=merged_credential,
                expires_at=refresh_result.expires_at,
                granted_scopes=granted_scopes,
                account_subject=refresh_result.account_subject,
                account_label=account_label,
                increment_security_version=security_changed,
            )

    async def mark_reauthentication_required(
        self,
        *,
        connection_id: str,
        security_version: int,
        credential_version: int,
        error_code: str,
    ) -> bool:
        """Move exactly the observed connected generation to ``reauth_required`` by CAS.

        WHO: Refresh failures here and ConnectorService after a provider rejects an admitted credential.
        WHEN: The provider has proved the credential generation unusable (``invalid_grant`` / HTTP 401).
        DATA FLOW: Holds lifecycle EX only for the SQLite CAS, which bumps ``security_version`` so every
            earlier snapshot, approval and in-flight admission becomes stale; sibling bindings share it.

        Args:
            connection_id (str): Shared provider connection whose credential was rejected.
            security_version (int): Security generation observed when the credential was admitted.
            credential_version (int): Credential generation that the provider rejected.
            error_code (str): Safe reason persisted as the connection's last error code.

        Returns:
            bool: ``True`` when this call committed the transition; ``False`` when another owner already
                changed that generation (reconnect, refresh, disconnect or an earlier transition).
        """
        async with self._lock_manager.lifecycle_lock(connection_id=connection_id, exclusive=True):
            return await self._repository.transition_reauth_required_cas(
                connection_id=connection_id,
                expected_security_version=security_version,
                expected_credential_version=credential_version,
                error_code=error_code,
            )

    async def _mark_reauthentication_required(
        self,
        *,
        connection_id: str,
        security_version: int,
        credential_version: int,
        error_code: str,
    ) -> None:
        """Persist a refresh-time reauthentication transition, rejecting a concurrently changed generation."""
        committed: bool = await self.mark_reauthentication_required(
            connection_id=connection_id,
            security_version=security_version,
            credential_version=credential_version,
            error_code=error_code,
        )
        if not committed:
            raise ConnectorStaleAuthorizationError("connection_changed_during_refresh")

    async def _record_refresh_transport_error(
        self, *, connection_id: str, security_version: int, credential_version: int
    ) -> None:
        """Record a safe transport failure without changing credentials or admission."""
        async with self._lock_manager.lifecycle_lock(connection_id=connection_id, exclusive=True):
            committed: bool = await self._repository.record_refresh_transport_error_cas(
                connection_id=connection_id,
                expected_security_version=security_version,
                expected_credential_version=credential_version,
                error_code="refresh_transport_error",
            )
        if not committed:
            raise ConnectorStaleAuthorizationError("connection_changed_during_refresh")
