"""Doubles for desktop sign-in tests (113.a.2.8 §9.3).

Only the remote identity provider and the OpenRouter HTTP boundary are faked. The credential store,
the OAuth flows, the device flow, the credential resolver and the OpenRouter service are the real classes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Optional

import httpx
import pytest

from src.agents.model_catalog.dao import CatalogRefreshResultDAO
from src.auth.browser_host import BrowserHost
from src.auth.credential_dao import AuthType, CredentialDAO, ProviderName, ResolvedCredentialDAO
from src.auth.credential_store import CredentialStore
from src.auth.device_authorization import DeviceAuthorizationFlow
from src.auth.oauth_flow import AuthorizationPresentationDAO, OAuthFlow
from src.auth.oauth_provider import (
    DeviceAuthorizationPollResultDAO,
    DeviceAuthorizationPollStatus,
    DeviceAuthorizationPresentationDAO,
    OAuthLoginMethod,
)
from src.auth.openrouter_authentication import OpenRouterAuthenticationService
from src.auth.provider_factory import OAuthAuthenticationFlow, OAuthFlowFactory
from src.desktop.auth.dao import SignInUpdateDAO
from src.integrations.openrouter.client import OpenRouterAPIClient
from src.integrations.openrouter.dao import OpenRouterKeyVerificationDAO
from tests.auth.test_device_authorization import _FakeDeviceProvider
from tests.auth.test_oauth_flow import _NoNetworkFauxProvider

__all__ = [
    "FailingPublisher",
    "FauxIdentityOAuthFactory",
    "RecordingPublisher",
    "ScriptedCatalogService",
    "scripted_openrouter_factory",
]

_GRAPHICAL_HOST: BrowserHost = BrowserHost(environment={"BROWSER": "test-recorder"}, platform="linux")
"""A host where the flow really calls the opener, whatever machine runs the suite."""


def completed_device_result(*, subject: str = "device@example.com") -> DeviceAuthorizationPollResultDAO:
    """Return one COMPLETE device poll carrying an OpenAI OAuth credential.

    Args:
        subject (str, optional): Subject the identity provider reports. Defaults to a test address.

    Returns:
        DeviceAuthorizationPollResultDAO: A poll that finishes the device flow on its first probe.
    """
    return DeviceAuthorizationPollResultDAO(
        status=DeviceAuthorizationPollStatus.COMPLETE,
        credential=CredentialDAO(
            provider=ProviderName.OPENAI,
            auth_type=AuthType.OAUTH,
            access_token="device-access-token",
            refresh_token="device-refresh-token",
            subject=subject,
        ),
    )


class RecordingPublisher:
    """Records each update in the order the attempt delivers it.

    WHAT: Yields once per update, so a delivery that interleaved with another would show up as a reordering.
    WHO: Passed as the ``publish`` seam of SignInAttempt and DesktopAuthenticationService.start.
    WHEN: Called by the attempt's single publisher task, one update at a time.
    """

    def __init__(self) -> None:
        """Start with no delivered updates."""
        self.updates: list[SignInUpdateDAO] = []

    async def record(self, update: SignInUpdateDAO) -> None:
        """Append one delivered update.

        Args:
            update (SignInUpdateDAO): The update the attempt delivers.
        """
        await asyncio.sleep(0)
        self.updates.append(update)

    def stages(self) -> list[str]:
        """Return the delivered stages in delivery order.

        Returns:
            list[str]: Each delivered update's stage.
        """
        return [update.stage for update in self.updates]


class FailingPublisher:
    """Publisher whose wire write fails on every update, with a message that must never be logged.

    WHO: Passed as the ``publish`` seam to show that a publish failure ends delivery.
    WHEN: Called once by the attempt's publisher task, then the publisher task ends.
    """

    def __init__(self) -> None:
        """Start with no recorded calls."""
        self.calls: int = 0

    async def record(self, update: SignInUpdateDAO) -> None:
        """Fail the delivery of one update.

        Args:
            update (SignInUpdateDAO): The update that could not be written.

        Raises:
            RuntimeError: Always, with a message that stands in for raw transport text.
        """
        del update
        self.calls += 1
        raise RuntimeError("publisher-transport-sentinel")


async def _no_wait(seconds: float) -> None:
    """Return at once instead of sleeping between device polls.

    Args:
        seconds (float): Requested wait. Ignored.
    """
    del seconds


class FauxIdentityOAuthFactory:
    """Build the real OAuth flows; only the remote identity provider is faked.

    WHAT: A browser attempt gets the real OAuthFlow over a no-network faux provider, an ephemeral loopback
        callback and the deadlines given here. A device attempt gets the real DeviceAuthorizationFlow over a
        scripted device provider with an immediate sleep. Every browser open lands in ``opened_urls``.
    WHO: Passed as the ``oauth_factory`` of SignInAttempt and DesktopAuthenticationService.
    WHEN: Called once per attempt; each call returns a fresh flow.
    """

    def __init__(
        self,
        *,
        callback_timeout_seconds: float = 5.0,
        manual_timeout_seconds: float = 5.0,
        device_results: Optional[list[DeviceAuthorizationPollResultDAO | BaseException]] = None,
    ) -> None:
        """Hold the deadlines and the scripted device results for every flow this factory builds.

        Args:
            callback_timeout_seconds (float, optional): Loopback callback deadline. Defaults to 5.
            manual_timeout_seconds (float, optional): Whole-attempt deadline. Defaults to 5.
            device_results (list[DeviceAuthorizationPollResultDAO | BaseException] | None, optional): Poll
                results, or errors to raise, for device flows. Defaults to one COMPLETE result.
        """
        self.opened_urls: list[str] = []
        self._callback_timeout_seconds: float = callback_timeout_seconds
        self._manual_timeout_seconds: float = manual_timeout_seconds
        self._device_results: list[DeviceAuthorizationPollResultDAO | BaseException] = (
            device_results if device_results is not None else [completed_device_result()]
        )

    def __call__(
        self,
        *,
        provider: ProviderName,
        login_method: OAuthLoginMethod,
        present_browser_authorization: Callable[[AuthorizationPresentationDAO], None],
        present_device_authorization: Callable[[DeviceAuthorizationPresentationDAO], None],
        authorization_response_receiver: Optional[Callable[[], Awaitable[str]]],
        present_callback_unavailable: Callable[[], None] = lambda: None,
    ) -> OAuthAuthenticationFlow:
        """Build the real flow for one login method.

        Args:
            provider (ProviderName): Provider the attempt signs in to.
            login_method (OAuthLoginMethod): Browser or device interaction.
            present_browser_authorization (Callable[[AuthorizationPresentationDAO], None]): Browser sink.
            present_device_authorization (Callable[[DeviceAuthorizationPresentationDAO], None]): Device sink.
            authorization_response_receiver (Callable[[], Awaitable[str]] | None): Pasted-response receiver.
            present_callback_unavailable (Callable[[], None], optional): Callback-deadline sink.

        Returns:
            OAuthAuthenticationFlow: A fresh real OAuthFlow or DeviceAuthorizationFlow.
        """
        if login_method is OAuthLoginMethod.BROWSER_AUTHORIZATION:
            return OAuthFlow(
                provider=_NoNetworkFauxProvider(provider=provider),
                present_authorization=present_browser_authorization,
                present_callback_unavailable=present_callback_unavailable,
                authorization_response_receiver=authorization_response_receiver,
                timeout_seconds=self._callback_timeout_seconds,
                manual_timeout_seconds=self._manual_timeout_seconds,
                webbrowser_open=self._record_open,
                browser_host=_GRAPHICAL_HOST,
            )
        return DeviceAuthorizationFlow(
            provider=_FakeDeviceProvider(results=list(self._device_results)),
            present=present_device_authorization,
            sleep=_no_wait,
        )

    def supported_login_methods(self, *, provider: ProviderName) -> frozenset[OAuthLoginMethod]:
        """Return the real interactions the provider implements.

        Args:
            provider (ProviderName): Provider to ask about.

        Returns:
            frozenset[OAuthLoginMethod]: The OAuthFlowFactory answer, unchanged.
        """
        return OAuthFlowFactory.supported_login_methods(provider=provider)

    def _record_open(self, url: str) -> bool:
        """Record one browser open instead of launching a browser.

        Args:
            url (str): The secret-bearing authorize URL the flow asked to open.

        Returns:
            bool: True, as a browser opener reports a successful launch.
        """
        self.opened_urls.append(url)
        return True


class ScriptedCatalogService:
    """Catalog refresh stub: answers the refresh that OpenRouter verification requests.

    WHO: Injected as OpenRouterAuthenticationService's catalog_service. The catalog is an internal
        collaborator whose network call is out of scope here.
    WHEN: Called once after a key verifies, never after a rejected key.
    """

    def __init__(self, *, result: CatalogRefreshResultDAO) -> None:
        """Hold the one outcome every refresh returns.

        Args:
            result (CatalogRefreshResultDAO): The refresh outcome to report.
        """
        self._result: CatalogRefreshResultDAO = result
        self.refresh_calls: int = 0

    async def refresh(
        self,
        *,
        provider: ProviderName,
        force: bool,
        resolved_credential: Optional[ResolvedCredentialDAO] = None,
        key_verification: Optional[OpenRouterKeyVerificationDAO] = None,
    ) -> CatalogRefreshResultDAO:
        """Record the call and return the scripted outcome.

        Args:
            provider (ProviderName): Provider whose catalog is refreshed.
            force (bool): Whether to refresh even when fresh.
            resolved_credential (ResolvedCredentialDAO | None, optional): Captured credential. Ignored.
            key_verification (OpenRouterKeyVerificationDAO | None, optional): Verification evidence. Ignored.

        Returns:
            CatalogRefreshResultDAO: The scripted outcome.
        """
        del provider, force, resolved_credential, key_verification
        self.refresh_calls += 1
        return self._result


def scripted_openrouter_factory(
    *,
    store: CredentialStore,
    verifies_key: bool,
    catalog: ScriptedCatalogService,
) -> Callable[[], OpenRouterAuthenticationService]:
    """Build the real OpenRouter service whose GET /key is answered by an in-memory transport.

    WHAT: The HTTP boundary answers 200 with a valid envelope when ``verifies_key`` is True and 401 otherwise.
        Everything above the transport, including persistence through ``store``, is real.
    WHO: Passed as SignInAttempt's and DesktopAuthenticationService's ``openrouter_factory``.
    WHEN: Called once per OpenRouter sign-in attempt.

    Args:
        store (CredentialStore): The real store the service persists a verified key into.
        verifies_key (bool): Whether OpenRouter accepts the key.
        catalog (ScriptedCatalogService): Catalog stub passed to the service.

    Returns:
        Callable[[], OpenRouterAuthenticationService]: Builds one fresh service per attempt.
    """

    def respond(request: httpx.Request) -> httpx.Response:
        """Answer the single verification request.

        Args:
            request (httpx.Request): The outgoing request. Its path is not checked.

        Returns:
            httpx.Response: Success envelope or rejection.
        """
        del request
        if verifies_key:
            return httpx.Response(status_code=200, json={"data": {}})
        return httpx.Response(status_code=401, json={"error": {"message": "rejected"}})

    transport: httpx.MockTransport = httpx.MockTransport(respond)

    def build_service() -> OpenRouterAuthenticationService:
        """Construct a fresh service over the in-memory transport.

        Returns:
            OpenRouterAuthenticationService: A service ready for one attempt.
        """
        return OpenRouterAuthenticationService(
            store=store,
            client_factory=lambda *, credential: OpenRouterAPIClient(
                credential=credential,
                http_client=httpx.AsyncClient(transport=transport),
            ),
            catalog_service=catalog,
        )

    return build_service


@pytest.fixture
def credential_store() -> CredentialStore:
    """Return the real credential store the desktop helper uses by default.

    The per-test SLO_HOME from the root conftest sets SLO_AUTH_FILE, so this is the same file the
    credential resolver reads.

    Returns:
        CredentialStore: Store over the per-test authentication file.
    """
    return CredentialStore()


@pytest.fixture
def oauth_factory() -> FauxIdentityOAuthFactory:
    """Return the real-flow factory with short deadlines.

    Returns:
        FauxIdentityOAuthFactory: Factory whose browser and device flows are real.
    """
    return FauxIdentityOAuthFactory(callback_timeout_seconds=5.0, manual_timeout_seconds=5.0)


@pytest.fixture
def publisher() -> RecordingPublisher:
    """Return an empty recording publisher.

    Returns:
        RecordingPublisher: Records every update the attempt delivers.
    """
    return RecordingPublisher()
