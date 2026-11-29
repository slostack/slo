"""DesktopAuthenticationService: the one entry the desktop helper calls for sign-in (113.a.2.8 §9.3)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Optional
from uuid import UUID

from src.auth.credential_dao import ProviderName
from src.auth.credential_store import CredentialStore
from src.auth.openrouter_authentication import OpenRouterAuthenticationService
from src.auth.provider_factory import OAuthFactory, OAuthFlowFactory
from src.desktop.auth.attempt import SignInAttempt, SignInPublisher
from src.desktop.auth.dao import ProviderAuthenticationListDAO, SignInMethod
from src.desktop.auth.status import ProviderAuthenticationReader
from src.desktop.protocol import DesktopRequestError

__all__ = ["DesktopAuthenticationService"]

_SIGN_IN_IN_PROGRESS_MESSAGE: str = "Another sign-in is in progress. Cancel it first."
_METHOD_UNSUPPORTED_MESSAGE: str = "This provider does not offer that sign-in method."
_NO_BROWSER_SIGN_IN_WAITING_MESSAGE: str = "No browser sign-in is waiting for a response."


def _decline_browser_open(url: str) -> bool:
    """Decline to open a browser. Main opens the authorize page on its own machine (113.a.2.8 §2.2).

    Args:
        url (str): The authorize URL a flow asks to open. Secret-bearing; never used.

    Returns:
        bool: Always False, so the flow reports that no browser was launched.
    """
    del url
    return False


class DesktopAuthenticationService:
    """Provider sign-in for the desktop: status reads, and at most one sign-in attempt at a time.

    WHAT: Guards each start (one running attempt, supported methods only). Routes a pasted response and a
        cancel to the current attempt only, and cancels that attempt on close. It owns the current attempt
        and nothing else; the attempt owns its tasks.
    WHO: DesktopHelper dispatches list_provider_authentications, start_provider_sign_in,
        submit_authorization_response and cancel_provider_sign_in here, and calls close when stdin closes.
    WHEN: Created once when the helper starts. The current attempt lives until a later start replaces it
        after it finished, or until cancel or close ends it.
    """

    def __init__(
        self,
        *,
        store: CredentialStore,
        reader: ProviderAuthenticationReader,
        oauth_factory: OAuthFactory,
        openrouter_factory: Callable[[], OpenRouterAuthenticationService],
    ) -> None:
        """Hold the collaborators every attempt and status read shares.

        Args:
            store (CredentialStore): The one owner of saved credentials.
            reader (ProviderAuthenticationReader): Builds the provider list and answers the method guard.
            oauth_factory (OAuthFactory): Builds the browser or device flow for each OAuth attempt.
            openrouter_factory (Callable[[], OpenRouterAuthenticationService]): Builds one OpenRouter
                service per attempt.
        """
        self._store: CredentialStore = store
        self._reader: ProviderAuthenticationReader = reader
        self._oauth_factory: OAuthFactory = oauth_factory
        self._openrouter_factory: Callable[[], OpenRouterAuthenticationService] = openrouter_factory
        self._current_attempt: Optional[SignInAttempt] = None

    @classmethod
    def create_default(cls) -> DesktopAuthenticationService:
        """Build the service the helper runs in production.

        WHO: DesktopHelper creates it once at start-up.
        WHEN: Before the helper answers its first request. The browser opener declines, so the helper never
            opens a page; main does.

        Returns:
            DesktopAuthenticationService: Service over the default credentials file and the real flows.
        """
        store: CredentialStore = CredentialStore()
        oauth_factory: OAuthFlowFactory = OAuthFlowFactory(webbrowser_open=_decline_browser_open)
        return cls(
            store=store,
            reader=ProviderAuthenticationReader(store=store, oauth_factory=oauth_factory),
            oauth_factory=oauth_factory,
            openrouter_factory=lambda: OpenRouterAuthenticationService(store=store),
        )

    def list_providers(self) -> ProviderAuthenticationListDAO:
        """Return the sign-in status of every provider.

        WHO: DesktopHelper answers list_provider_authentications with it.
        WHEN: On every provider-list read, including after a sign-in ends.

        Returns:
            ProviderAuthenticationListDAO: One row per provider. Never carries a secret.

        Raises:
            DesktopRequestError: credential_store_unavailable when the credentials file is corrupt.
        """
        return self._reader.read()

    async def start(
        self,
        *,
        attempt_id: UUID,
        provider: ProviderName,
        method: SignInMethod,
        api_key: Optional[str],
        publish: SignInPublisher,
    ) -> None:
        """Start one sign-in attempt. It answers at once; its updates arrive through publish.

        WHO: DesktopHelper answers start_provider_sign_in with {} after this returns.
        WHEN: Only when no attempt is running and the provider offers the method.

        Args:
            attempt_id (UUID): Renderer-generated id of the new attempt.
            provider (ProviderName): Provider to sign in to.
            method (SignInMethod): Sign-in method to run.
            api_key (Optional[str]): Typed key for an api_key attempt. Secret.
            publish (SignInPublisher): Delivers each update of this attempt to the wire.

        Raises:
            DesktopRequestError: sign_in_in_progress while another attempt is running;
                sign_in_method_unsupported when the provider does not offer the method.
        """
        if self._is_attempt_running():
            raise DesktopRequestError(code="sign_in_in_progress", message=_SIGN_IN_IN_PROGRESS_MESSAGE)
        if method not in self._reader.methods_for(provider=provider):
            raise DesktopRequestError(code="sign_in_method_unsupported", message=_METHOD_UNSUPPORTED_MESSAGE)
        attempt: SignInAttempt = SignInAttempt(
            attempt_id=attempt_id,
            provider=provider,
            method=method,
            api_key=api_key,
            store=self._store,
            oauth_factory=self._oauth_factory,
            openrouter_factory=self._openrouter_factory,
            publish=publish,
        )
        self._current_attempt = attempt
        attempt.start()

    async def submit_authorization_response(self, *, attempt_id: UUID, authorization_response: str) -> None:
        """Hand a pasted browser response to the current attempt.

        WHO: DesktopHelper answers submit_authorization_response with {} after this returns.
        WHEN: While a browser attempt waits for its response.

        Args:
            attempt_id (UUID): The attempt the response answers.
            authorization_response (str): The pasted response. Secret.

        Raises:
            DesktopRequestError: sign_in_not_found when attempt_id is not the current attempt, or the attempt
                is not a browser sign-in waiting for a response; authorization_response_already_submitted
                for a second response.
        """
        attempt: Optional[SignInAttempt] = self._attempt_for(attempt_id=attempt_id)
        if attempt is None:
            raise DesktopRequestError(code="sign_in_not_found", message=_NO_BROWSER_SIGN_IN_WAITING_MESSAGE)
        attempt.accept_authorization_response(authorization_response=authorization_response)

    async def cancel(self, *, attempt_id: UUID) -> None:
        """Cancel the current attempt if attempt_id names it. Any other id does nothing.

        WHO: DesktopHelper answers cancel_provider_sign_in with {} after this returns.
        WHEN: When the person backs out, closes the dialog, or the window goes away.

        Args:
            attempt_id (UUID): The attempt to cancel.
        """
        attempt: Optional[SignInAttempt] = self._attempt_for(attempt_id=attempt_id)
        if attempt is not None:
            await attempt.cancel()

    async def close(self) -> None:
        """Cancel the current attempt, if any, and wait until it has ended.

        WHO: DesktopHelper.serve calls it when stdin closes, before the gateway closes.
        WHEN: At helper shutdown. A later close is a no-op.
        """
        if self._current_attempt is not None:
            await self._current_attempt.cancel()

    def _is_attempt_running(self) -> bool:
        """Return whether the current attempt is still running.

        Returns:
            bool: True when an attempt exists and has not finished.
        """
        return self._current_attempt is not None and not self._current_attempt.is_finished()

    def _attempt_for(self, *, attempt_id: UUID) -> Optional[SignInAttempt]:
        """Return the current attempt when its id matches.

        Args:
            attempt_id (UUID): The id a request names.

        Returns:
            Optional[SignInAttempt]: The current attempt, or None when the id names no current attempt.
        """
        if self._current_attempt is None or self._current_attempt.attempt_id != attempt_id:
            return None
        return self._current_attempt
