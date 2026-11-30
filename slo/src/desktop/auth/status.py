"""Provider sign-in status and offered methods for the desktop provider list (113.a.2.8 §4.1)."""

from __future__ import annotations

from typing import Optional

from config.logger import log_error
from src.auth.credential_dao import (
    AuthenticationFileDAO,
    CredentialDAO,
    CredentialSource,
    ProviderName,
    ResolvedCredentialDAO,
)
from src.auth.credential_resolver import CredentialResolver
from src.auth.credential_store import CredentialStore, CredentialStoreCorruptError
from src.auth.oauth_provider import OAuthLoginMethod
from src.auth.provider_directory import PROVIDER_DISPLAY_NAMES
from src.auth.provider_factory import OAuthFactory
from src.desktop.auth.dao import (
    ProviderAuthenticationDAO,
    ProviderAuthenticationListDAO,
    SignInMethod,
)
from src.desktop.protocol import DesktopRequestError

__all__ = ["ProviderAuthenticationReader"]

_OAUTH_SIGN_IN_METHODS: tuple[tuple[OAuthLoginMethod, SignInMethod], ...] = (
    (OAuthLoginMethod.BROWSER_AUTHORIZATION, "browser_authorization"),
    (OAuthLoginMethod.DEVICE_AUTHORIZATION, "device_authorization"),
)
"""OAuth interactions in the order §4.1 lists them, with their wire names. API key always comes last."""

_BLANK_OPENROUTER_NOTICE: str = "SLO_OPENROUTER_API_KEY is set but blank. Unset it or set a key."
_CREDENTIALS_UNREADABLE_MESSAGE: str = "The Slo credentials file cannot be read."


class ProviderAuthenticationReader:
    """Read the sign-in status and the offered methods of every provider.

    WHAT: Applies the §4.1 precedence. A credential the resolver returns is signed_in. Otherwise a stored
        row that has expired is expired. Otherwise the provider is signed_out. Only state is read, never
        the secret.
    WHO: DesktopAuthenticationService calls read for the provider list and methods_for before each sign-in.
    WHEN: On every status read. It keeps no state between reads.
    """

    def __init__(self, *, store: CredentialStore, oauth_factory: OAuthFactory) -> None:
        """Hold the store that answers expired-row and corruption checks, and the OAuth capability source.

        Args:
            store (CredentialStore): The credential store. The resolver reads the same file by default.
            oauth_factory (OAuthFactory): Source of each provider's OAuth interactions.
        """
        self._store: CredentialStore = store
        self._oauth_factory: OAuthFactory = oauth_factory

    def methods_for(self, *, provider: ProviderName) -> list[SignInMethod]:
        """Return the sign-in methods a provider offers, in the order the dialog shows them.

        WHO: read calls it for each row. DesktopAuthenticationService.start uses it to refuse unknown methods.
        WHEN: Before a sign-in starts and before each status row is built. It performs no I/O.

        Args:
            provider (ProviderName): Provider to describe.

        Returns:
            list[SignInMethod]: Browser and device methods the provider implements, then "api_key".
        """
        supported: frozenset[OAuthLoginMethod] = self._oauth_factory.supported_login_methods(
            provider=provider
        )
        oauth_methods: list[SignInMethod] = [
            method for login_method, method in _OAUTH_SIGN_IN_METHODS if login_method in supported
        ]
        return [*oauth_methods, "api_key"]

    def read(self) -> ProviderAuthenticationListDAO:
        """Return one status row per provider, in PROVIDER_DISPLAY_NAMES order.

        WHO: DesktopAuthenticationService.list_providers answers list_provider_authentications with it.
        WHEN: On every provider-list read, including after a sign-in ends so the list shows the new state.

        Returns:
            ProviderAuthenticationListDAO: One row per provider. Never carries a secret.

        Raises:
            DesktopRequestError: With code credential_store_unavailable when the credentials file is corrupt.
        """
        envelope: AuthenticationFileDAO = self._load_envelope()
        return ProviderAuthenticationListDAO(
            providers=[
                self._status_for(provider=provider, display_name=display_name, envelope=envelope)
                for provider, display_name in PROVIDER_DISPLAY_NAMES
            ],
        )

    def _load_envelope(self) -> AuthenticationFileDAO:
        """Load the credentials file once per read, so a corrupt file surfaces even when an env var wins.

        Returns:
            AuthenticationFileDAO: The owned rows of both credential files.

        Raises:
            DesktopRequestError: With code credential_store_unavailable when either file is corrupt.
        """
        try:
            return self._store.load()
        except CredentialStoreCorruptError:
            raise DesktopRequestError(
                code="credential_store_unavailable",
                message=_CREDENTIALS_UNREADABLE_MESSAGE,
            ) from None

    def _status_for(
        self,
        *,
        provider: ProviderName,
        display_name: str,
        envelope: AuthenticationFileDAO,
    ) -> ProviderAuthenticationDAO:
        """Build one provider row by the §4.1 precedence.

        WHO: read calls it once per provider, in display order.
        WHEN: After the credentials file has loaded for this read.

        Args:
            provider (ProviderName): Provider the row describes.
            display_name (str): Label the row shows.
            envelope (AuthenticationFileDAO): The owned rows loaded for this read.

        Returns:
            ProviderAuthenticationDAO: The row. Blank OpenRouter environment yields signed_out with a notice.
        """
        signed_out: ProviderAuthenticationDAO = ProviderAuthenticationDAO(
            provider=provider,
            display_name=display_name,
            methods=self.methods_for(provider=provider),
            state="signed_out",
        )
        try:
            resolved: Optional[ResolvedCredentialDAO] = CredentialResolver.resolve_with_source(
                provider=provider
            )
        except ValueError as error:
            return self._unresolvable_source_status(signed_out=signed_out, error=error)
        if resolved is not None:
            return self._signed_in_status(signed_out=signed_out, resolved=resolved)
        return self._stored_row_status(signed_out=signed_out, stored=envelope.providers.get(provider))

    @staticmethod
    def _unresolvable_source_status(
        *, signed_out: ProviderAuthenticationDAO, error: ValueError
    ) -> ProviderAuthenticationDAO:
        """Build the row for a provider whose credential source the resolver refused.

        WHEN: The resolver raised ValueError for this provider. For OpenRouter that means a blank
            SLO_OPENROUTER_API_KEY. For any other provider it means a malformed source (for example a
            legacy Claude file with a non-text token), which is no credential.

        Args:
            signed_out (ProviderAuthenticationDAO): The provider's signed_out row.
            error (ValueError): The resolver's error. Only its type is logged: its text can quote the
                stored value.

        Returns:
            ProviderAuthenticationDAO: signed_out, with the blank-key notice for OpenRouter.
        """
        if signed_out.provider is ProviderName.OPENROUTER:
            return signed_out.model_copy(
                update={"source": CredentialSource.ENVIRONMENT, "notice": _BLANK_OPENROUTER_NOTICE}
            )
        log_error(
            msg="Provider credential source is unreadable.",
            stack_trace=False,
            provider=signed_out.provider.value,
            error_type=type(error).__name__,
        )
        return signed_out

    @staticmethod
    def _signed_in_status(
        *, signed_out: ProviderAuthenticationDAO, resolved: ResolvedCredentialDAO
    ) -> ProviderAuthenticationDAO:
        """Build the signed_in row from the credential the resolver returned. Never copies the secret.

        Args:
            signed_out (ProviderAuthenticationDAO): The provider's signed_out row.
            resolved (ResolvedCredentialDAO): The winning credential and its source.

        Returns:
            ProviderAuthenticationDAO: signed_in, with source, auth type, subject and expiry.
        """
        return signed_out.model_copy(
            update={
                "state": "signed_in",
                "source": resolved.source,
                "auth_type": resolved.credential.auth_type,
                "subject": resolved.credential.subject,
                "expires_at": resolved.credential.expires_at,
            }
        )

    @staticmethod
    def _stored_row_status(
        *, signed_out: ProviderAuthenticationDAO, stored: Optional[CredentialDAO]
    ) -> ProviderAuthenticationDAO:
        """Build the row when no source resolved: expired for an expired stored row, else signed_out.

        Args:
            signed_out (ProviderAuthenticationDAO): The provider's signed_out row.
            stored (Optional[CredentialDAO]): The provider's stored row, if any. Secret; never copied.

        Returns:
            ProviderAuthenticationDAO: expired with the stored row's metadata, or signed_out.
        """
        if stored is None or not stored.is_expired:
            return signed_out
        return signed_out.model_copy(
            update={
                "state": "expired",
                "source": CredentialSource.STORE,
                "auth_type": stored.auth_type,
                "subject": stored.subject,
                "expires_at": stored.expires_at,
            }
        )
