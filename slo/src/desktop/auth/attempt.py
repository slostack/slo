"""One running provider sign-in attempt: mechanism, ordered updates and cancellation (113.a.2.8 §9.3)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Optional
from uuid import UUID

from config.logger import log_error
from src.auth.credential_dao import AuthType, CredentialDAO, OpenRouterAuthenticationResultDAO, ProviderName
from src.auth.credential_store import CredentialStore, CredentialStoreCorruptError
from src.auth.oauth_failure import OAuthFailureDAO
from src.auth.oauth_flow import AuthorizationPresentationDAO
from src.auth.oauth_provider import DeviceAuthorizationPresentationDAO, OAuthLoginMethod
from src.auth.openrouter_authentication import OpenRouterAuthenticationService
from src.auth.provider_factory import OAuthAuthenticationFlow, OAuthFactory
from src.desktop.auth.dao import SignInFailureCode, SignInMethod, SignInStage, SignInUpdateDAO
from src.desktop.protocol import DesktopRequestError

__all__ = ["SignInAttempt", "SignInPublisher"]

SignInPublisher = Callable[[SignInUpdateDAO], Awaitable[None]]
"""Delivers one update onto the wire. Only the attempt's publisher task awaits it, one update at a time."""

_TERMINAL_STAGES: frozenset[SignInStage] = frozenset({"succeeded", "failed"})
"""A delivered terminal update ends the publisher task: nothing follows it for this attempt."""

_API_KEY_SAVED_MESSAGE: str = "API key saved."
_SIGNED_IN_MESSAGE: str = "Signed in."
_RESPONSE_ALREADY_SUBMITTED_MESSAGE: str = "A response was already submitted for this sign-in."
_NO_BROWSER_SIGN_IN_WAITING_MESSAGE: str = "No browser sign-in is waiting for a response."
_OPENROUTER_VERIFYING_MESSAGE: str = "Verifying OpenRouter key…"
_CREDENTIAL_NOT_SAVED_MESSAGE: str = "Slo could not save the credential. Check the Slo credentials file."


class SignInAttempt:
    """One sign-in to one provider with one method.

    WHAT: Runs the method's mechanism on a task and reports each step as a SignInUpdateDAO. Every update goes
        through one queue and one publisher task, so updates reach the wire in the order the mechanism
        produced them, even though the flows' presentation sinks are synchronous. The attempt owns its tasks,
        its queue and its one-slot authorization-response channel.
    WHO: DesktopAuthenticationService creates one per accepted start and calls start,
        accept_authorization_response, is_finished and cancel on it. No other caller touches its tasks.
    WHEN: Created once per sign-in. start runs it. cancel ends it. A finished attempt is never restarted.
    LIFETIME: start creates the run task and the publisher task. They end when the mechanism reaches
        succeeded or failed and that update is delivered, when a delivery fails, or when cancel awaits them.
    """

    def __init__(
        self,
        *,
        attempt_id: UUID,
        provider: ProviderName,
        method: SignInMethod,
        api_key: Optional[str],
        store: CredentialStore,
        oauth_factory: OAuthFactory,
        openrouter_factory: Callable[[], OpenRouterAuthenticationService],
        publish: SignInPublisher,
    ) -> None:
        """Hold the inputs of one attempt. No task runs until start.

        Args:
            attempt_id (UUID): Renderer-generated id every update carries.
            provider (ProviderName): Provider to sign in to.
            method (SignInMethod): Mechanism to run.
            api_key (Optional[str]): Typed key for an api_key attempt; None for OAuth methods. Secret.
            store (CredentialStore): The one owner of saved credentials.
            oauth_factory (OAuthFactory): Builds the browser or device flow for an OAuth method.
            openrouter_factory (Callable[[], OpenRouterAuthenticationService]): Builds one OpenRouter service
                per OpenRouter attempt.
            publish (SignInPublisher): Delivers each update to the wire.
        """
        self._attempt_id: UUID = attempt_id
        self._provider: ProviderName = provider
        self._method: SignInMethod = method
        self._api_key: Optional[str] = api_key
        self._store: CredentialStore = store
        self._oauth_factory: OAuthFactory = oauth_factory
        self._openrouter_factory: Callable[[], OpenRouterAuthenticationService] = openrouter_factory
        self._publish: SignInPublisher = publish
        self._updates: asyncio.Queue[SignInUpdateDAO] = asyncio.Queue()
        self._authorization_responses: asyncio.Queue[str] = asyncio.Queue(maxsize=1)
        self._response_submitted: bool = False
        self._run_task: Optional[asyncio.Task[None]] = None
        self._publisher_task: Optional[asyncio.Task[None]] = None

    @property
    def attempt_id(self) -> UUID:
        """Return the renderer-generated id this attempt answers to.

        Returns:
            UUID: The id given at construction.
        """
        return self._attempt_id

    def start(self) -> None:
        """Create the publisher task and the run task.

        WHO: DesktopAuthenticationService.start calls it once, after it accepted the attempt.
        WHEN: Before the mechanism produces its first update. Must run on the helper's event loop.
        """
        self._publisher_task = asyncio.create_task(self._deliver_updates())
        self._run_task = asyncio.create_task(self._run_sign_in())

    def is_finished(self) -> bool:
        """Return whether the mechanism has ended and its updates have been delivered or delivery has ended.

        WHO: DesktopAuthenticationService uses it to refuse a second start, and a response after finish.
        WHEN: At any time. Before start, the attempt is not finished.

        Returns:
            bool: True once both tasks are done.
        """
        if self._run_task is None or self._publisher_task is None:
            return False
        return self._run_task.done() and self._publisher_task.done()

    async def cancel(self) -> None:
        """Cancel the run and the publisher, then wait until both have ended.

        WHO: DesktopAuthenticationService.cancel for the current attempt, and close at helper shutdown.
        WHEN: At any time. Cancelling a finished attempt does nothing. On return, no update is delivered.
        EFFECT: Cancelling the run task closes the loopback callback server, so its port is free on return.

        Raises:
            asyncio.CancelledError: If the caller of cancel is itself cancelled while it waits.
        """
        tasks: list[asyncio.Task[None]] = [
            task for task in (self._run_task, self._publisher_task) if task is not None
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def accept_authorization_response(self, *, authorization_response: str) -> None:
        """Hand one pasted browser response to the waiting flow, at most once per attempt.

        WHO: DesktopAuthenticationService.submit_authorization_response, for the current attempt only.
        WHEN: While a browser attempt runs. The flow reads the one-slot channel once, so the first accepted
            response is the only one that can complete sign-in.

        Args:
            authorization_response (str): The pasted code, code#state, query string or redirect URL. Secret.

        Raises:
            DesktopRequestError: sign_in_not_found when the attempt is not a browser sign-in or has finished;
                authorization_response_already_submitted when a response was already accepted.
        """
        if self._method != "browser_authorization" or self.is_finished():
            raise DesktopRequestError(code="sign_in_not_found", message=_NO_BROWSER_SIGN_IN_WAITING_MESSAGE)
        if self._response_submitted:
            raise DesktopRequestError(
                code="authorization_response_already_submitted",
                message=_RESPONSE_ALREADY_SUBMITTED_MESSAGE,
            )
        self._response_submitted = True
        self._authorization_responses.put_nowait(authorization_response)

    async def _run_sign_in(self) -> None:
        """Run the selected mechanism and report any failure as a failed update.

        WHO: The run task created by start.
        WHEN: Once per attempt. Cancellation is not an Exception, so it propagates and nothing is published.
        """
        try:
            await self._run_selected_method()
        except Exception as error:
            failure: OAuthFailureDAO = OAuthFailureDAO.from_error(error=error)
            if failure.code == "sign_in_failed":
                log_error(
                    msg="Desktop sign-in failed.",
                    stack_trace=False,
                    provider=self._provider.value,
                    error_type=type(error).__name__,
                )
            self._fail(failure_code=failure.code, message=failure.message)

    async def _run_selected_method(self) -> None:
        """Route the attempt to the mechanism its method names.

        WHO: _run_sign_in.
        WHEN: Once per attempt, first thing on the run task.
        """
        if self._method == "browser_authorization":
            await self._sign_in_with_oauth(login_method=OAuthLoginMethod.BROWSER_AUTHORIZATION)
            return
        if self._method == "device_authorization":
            await self._sign_in_with_oauth(login_method=OAuthLoginMethod.DEVICE_AUTHORIZATION)
            return
        if self._provider is ProviderName.OPENROUTER:
            await self._sign_in_with_openrouter()
            return
        self._sign_in_with_api_key()

    async def _sign_in_with_oauth(self, *, login_method: OAuthLoginMethod) -> None:
        """Run the browser or device flow and save the credential it completes (113.a.2.8 §4.4, §4.5).

        WHO: _run_selected_method for the two OAuth methods.
        WHEN: Once per attempt, on the run task. The flow's presentation sinks publish the instructions
            while it runs. The response channel is passed to every flow; the device flow never reads it,
            and accept_authorization_response refuses non-browser attempts.

        Args:
            login_method (OAuthLoginMethod): Browser or device interaction to build.
        """
        flow: OAuthAuthenticationFlow = self._oauth_factory(
            provider=self._provider,
            login_method=login_method,
            present_browser_authorization=self._present_browser_authorization,
            present_device_authorization=self._present_device_authorization,
            authorization_response_receiver=self._authorization_responses.get,
            present_callback_unavailable=self._present_callback_unavailable,
        )
        credential: CredentialDAO = await flow.invoke()
        self._save_and_succeed(credential=credential, message=_SIGNED_IN_MESSAGE)

    def _present_browser_authorization(self, presentation: AuthorizationPresentationDAO) -> None:
        """Queue the browser instructions. The authorize URL goes to main only (113.a.2.8 §2.3).

        WHO: The OAuth flow, synchronously, once it has bound its loopback callback.
        WHEN: Before the flow waits for a callback or a pasted response.

        Args:
            presentation (AuthorizationPresentationDAO): The authorize URL and the redirect URI.
        """
        self._updates.put_nowait(
            SignInUpdateDAO(
                attempt_id=self._attempt_id,
                provider=self._provider,
                method=self._method,
                stage="browser_authorization",
                authorization_page_url=presentation.authorize_url,
                redirect_uri=presentation.redirect_uri,
            )
        )

    def _present_device_authorization(self, presentation: DeviceAuthorizationPresentationDAO) -> None:
        """Queue the device code and verification page. Main does not open the page itself (113.a.2.8 §4.5).

        WHO: The device flow, synchronously, once the provider issued the code.
        WHEN: Before the flow starts polling.

        Args:
            presentation (DeviceAuthorizationPresentationDAO): Code, page and remaining lifetime.
        """
        self._updates.put_nowait(
            SignInUpdateDAO(
                attempt_id=self._attempt_id,
                provider=self._provider,
                method=self._method,
                stage="device_authorization",
                user_code=presentation.user_code,
                verification_uri=presentation.verification_uri,
                expires_in_seconds=presentation.expires_in_seconds,
                authorization_page_url=presentation.verification_uri,
            )
        )

    def _present_callback_unavailable(self) -> None:
        """Queue the notice that the loopback callback missed its deadline; a pasted response still works.

        WHO: The OAuth flow, once per attempt, when only the callback deadline lapses.
        WHEN: While the pasted-response channel is still open.
        """
        self._updates.put_nowait(
            SignInUpdateDAO(
                attempt_id=self._attempt_id,
                provider=self._provider,
                method=self._method,
                stage="callback_unavailable",
            )
        )

    def _sign_in_with_api_key(self) -> None:
        """Save the received key, with no verification, for a direct provider (113.a.2.8 §4.2).

        WHO: _run_selected_method for an api_key attempt on a direct provider.
        WHEN: Once per attempt, on the run task.
        """
        credential: CredentialDAO = CredentialDAO(
            provider=self._provider,
            auth_type=AuthType.API_KEY,
            access_token=self._required_api_key(),
        )
        self._save_and_succeed(credential=credential, message=_API_KEY_SAVED_MESSAGE)

    async def _sign_in_with_openrouter(self) -> None:
        """Verify the typed key with OpenRouter, then succeed or fail on its result (113.a.2.8 §4.3).

        WHO: _run_selected_method for an api_key attempt on OpenRouter. The OpenRouter service saves the
            key itself, only after OpenRouter verified it.
        WHEN: Once per attempt, on the run task. Cancelling the run task cancels the verification.
        """
        self._updates.put_nowait(
            SignInUpdateDAO(
                attempt_id=self._attempt_id,
                provider=self._provider,
                method=self._method,
                stage="verifying",
                message=_OPENROUTER_VERIFYING_MESSAGE,
            )
        )
        openrouter_service: OpenRouterAuthenticationService = self._openrouter_factory()
        result: OpenRouterAuthenticationResultDAO = await openrouter_service.invoke(
            submitted_key=self._required_api_key()
        )
        if result.key_verified:
            self._succeed(subject=None, message=result.safe_message)
            return
        self._fail(failure_code="openrouter_not_verified", message=result.safe_message)

    def _save_and_succeed(self, *, credential: CredentialDAO, message: str) -> None:
        """Persist a credential, then publish succeeded, or failed when the store refuses the write.

        WHO: Every path that produced a credential: the direct API key and the OAuth completion.
        WHEN: Once, after the mechanism produced the credential and before any other terminal update.

        Args:
            credential (CredentialDAO): The credential to save. Secret.
            message (str): Safe message published with succeeded.
        """
        try:
            self._store.persist(cred=credential)
        except (CredentialStoreCorruptError, OSError):
            self._fail(failure_code="credential_store_unavailable", message=_CREDENTIAL_NOT_SAVED_MESSAGE)
        else:
            self._succeed(subject=credential.subject, message=message)

    def _required_api_key(self) -> str:
        """Return the typed key for an api_key attempt.

        WHO: The api_key mechanisms.
        WHEN: On the run task. The protocol DAO guarantees the key for api_key, so its absence is a bug.

        Returns:
            str: The typed key, exactly as received.

        Raises:
            RuntimeError: The attempt was started as api_key without a key.
        """
        if self._api_key is None:
            raise RuntimeError("api_key sign-in started without a key.")
        return self._api_key

    def _succeed(self, *, subject: Optional[str], message: str) -> None:
        """Queue the terminal succeeded update.

        Args:
            subject (Optional[str]): Subject of the saved credential, if any.
            message (str): Safe message for the person.
        """
        self._updates.put_nowait(
            SignInUpdateDAO(
                attempt_id=self._attempt_id,
                provider=self._provider,
                method=self._method,
                stage="succeeded",
                subject=subject,
                message=message,
            )
        )

    def _fail(self, *, failure_code: SignInFailureCode, message: str) -> None:
        """Queue the terminal failed update.

        Args:
            failure_code (SignInFailureCode): Stable code of the failure.
            message (str): Fixed, safe copy for the person. Never exception text or a secret.
        """
        self._updates.put_nowait(
            SignInUpdateDAO(
                attempt_id=self._attempt_id,
                provider=self._provider,
                method=self._method,
                stage="failed",
                failure_code=failure_code,
                message=message,
            )
        )

    async def _deliver_updates(self) -> None:
        """Deliver queued updates in order until a terminal update is delivered or a delivery fails.

        WHO: The publisher task created by start, which runs beside the run task.
        WHEN: From start until the terminal update is delivered. A failed delivery is logged by exception
            type name only, then this task ends and later updates are not delivered.
        """
        while True:
            update: SignInUpdateDAO = await self._updates.get()
            try:
                await self._publish(update)
            except Exception as error:
                log_error(
                    msg="Sign-in update delivery failed.",
                    stack_trace=False,
                    provider=self._provider.value,
                    error_type=type(error).__name__,
                )
                return
            if update.stage in _TERMINAL_STAGES:
                return
