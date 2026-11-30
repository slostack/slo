"""Tests for the desktop sign-in service: start guards, response routing, cancel and close (113.a.2.8 §6, §9.3)."""

from __future__ import annotations

import asyncio
import socket
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest

from src.auth.credential_dao import AuthType, CredentialDAO, CredentialSource, ProviderName
from src.auth.credential_store import CredentialStore
from src.auth.openrouter_authentication import OpenRouterAuthenticationService
from src.desktop.auth.dao import ProviderAuthenticationDAO, SignInUpdateDAO
from src.desktop.auth.service import DesktopAuthenticationService
from src.desktop.auth.status import ProviderAuthenticationReader
from src.desktop.protocol import DesktopRequestError
from tests.desktop.auth.conftest import FauxIdentityOAuthFactory, RecordingPublisher


def _refused_openrouter_factory() -> OpenRouterAuthenticationService:
    """Fail the test when a sign-in that must not verify with OpenRouter reaches it.

    Raises:
        AssertionError: Always.
    """
    raise AssertionError("the OpenRouter service must not run in this test")


def _service(
    *,
    store: CredentialStore,
    oauth_factory: FauxIdentityOAuthFactory,
) -> DesktopAuthenticationService:
    """Build the real service over the real store, reader and flows.

    Args:
        store (CredentialStore): The real credential store.
        oauth_factory (FauxIdentityOAuthFactory): Real-flow factory with a faux identity provider.

    Returns:
        DesktopAuthenticationService: A service whose OpenRouter builder refuses to run.
    """
    return DesktopAuthenticationService(
        store=store,
        reader=ProviderAuthenticationReader(store=store, oauth_factory=oauth_factory),
        oauth_factory=oauth_factory,
        openrouter_factory=_refused_openrouter_factory,
    )


async def _wait_for_stage(*, publisher: RecordingPublisher, stage: str) -> None:
    """Wait, with a bound, until the publisher has delivered a stage.

    Args:
        publisher (RecordingPublisher): The recorder to watch.
        stage (str): The stage to wait for.
    """
    async with asyncio.timeout(5.0):
        while stage not in publisher.stages():
            await asyncio.sleep(0.01)


async def _wait_for_terminal(*, publisher: RecordingPublisher) -> None:
    """Wait, with a bound, until the publisher has delivered a succeeded or failed update.

    Args:
        publisher (RecordingPublisher): The recorder to watch.
    """
    async with asyncio.timeout(5.0):
        while not set(publisher.stages()) & {"succeeded", "failed"}:
            await asyncio.sleep(0.01)


def _state_from_publisher(*, publisher: RecordingPublisher) -> str:
    """Return the CSRF state from the browser instructions the publisher delivered.

    Args:
        publisher (RecordingPublisher): Holds the browser_authorization update.

    Returns:
        str: The state query value of the authorize URL.
    """
    presented: SignInUpdateDAO = next(
        update for update in publisher.updates if update.stage == "browser_authorization"
    )
    return parse_qs(urlsplit(presented.authorization_page_url or "").query)["state"][0]


class TestDesktopAuthenticationServiceStart:
    """Start refuses a second running attempt and an unsupported method, and accepts a supported one."""

    async def test_start_refuses_sign_in_in_progress_when_current_attempt_is_still_waiting(
        self,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN a browser attempt is waiting THEN a second start is refused with sign_in_in_progress and publishes nothing."""
        service: DesktopAuthenticationService = _service(store=credential_store, oauth_factory=oauth_factory)
        first: RecordingPublisher = RecordingPublisher()
        await service.start(
            attempt_id=uuid4(),
            provider=ProviderName.ANTHROPIC,
            method="browser_authorization",
            api_key=None,
            publish=first.record,
        )
        await _wait_for_stage(publisher=first, stage="browser_authorization")
        second: RecordingPublisher = RecordingPublisher()

        with pytest.raises(DesktopRequestError) as refused:
            await service.start(
                attempt_id=uuid4(),
                provider=ProviderName.OPENAI,
                method="device_authorization",
                api_key=None,
                publish=second.record,
            )

        assert refused.value.error.code == "sign_in_in_progress"
        assert refused.value.error.message == "Another sign-in is in progress. Cancel it first."
        assert second.updates == []
        await service.close()

    async def test_start_refuses_sign_in_method_unsupported_when_provider_lacks_the_method(
        self,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN Kimi is asked for browser sign-in THEN the start is refused with sign_in_method_unsupported and nothing runs."""
        service: DesktopAuthenticationService = _service(store=credential_store, oauth_factory=oauth_factory)
        publisher: RecordingPublisher = RecordingPublisher()

        with pytest.raises(DesktopRequestError) as refused:
            await service.start(
                attempt_id=uuid4(),
                provider=ProviderName.KIMI_FOR_CODING,
                method="browser_authorization",
                api_key=None,
                publish=publisher.record,
            )

        assert refused.value.error.code == "sign_in_method_unsupported"
        assert refused.value.error.message == "This provider does not offer that sign-in method."
        assert publisher.updates == []
        assert oauth_factory.opened_urls == []

    async def test_start_saves_api_key_and_list_shows_it_signed_in_when_method_is_supported(
        self,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN a Kimi API key is started THEN it is saved, succeeded is published, and the provider list reads it as signed in."""
        service: DesktopAuthenticationService = _service(store=credential_store, oauth_factory=oauth_factory)
        publisher: RecordingPublisher = RecordingPublisher()

        await service.start(
            attempt_id=uuid4(),
            provider=ProviderName.KIMI_FOR_CODING,
            method="api_key",
            api_key="kimi-service-key",
            publish=publisher.record,
        )
        await _wait_for_terminal(publisher=publisher)

        assert publisher.stages() == ["succeeded"]
        listed: dict[ProviderName, ProviderAuthenticationDAO] = {
            row.provider: row for row in service.list_providers().providers
        }
        assert (listed[ProviderName.KIMI_FOR_CODING].state, listed[ProviderName.KIMI_FOR_CODING].source) == (
            "signed_in",
            CredentialSource.STORE,
        )

    async def test_start_accepts_a_new_attempt_when_the_previous_attempt_has_finished(
        self,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN the previous attempt has finished THEN a later start is accepted and runs to succeeded."""
        service: DesktopAuthenticationService = _service(store=credential_store, oauth_factory=oauth_factory)
        first: RecordingPublisher = RecordingPublisher()
        await service.start(
            attempt_id=uuid4(),
            provider=ProviderName.KIMI_FOR_CODING,
            method="api_key",
            api_key="kimi-first-key",
            publish=first.record,
        )
        await _wait_for_terminal(publisher=first)
        second: RecordingPublisher = RecordingPublisher()

        await service.start(
            attempt_id=uuid4(),
            provider=ProviderName.OPENAI,
            method="api_key",
            api_key="openai-second-key",
            publish=second.record,
        )
        await _wait_for_terminal(publisher=second)

        assert second.stages() == ["succeeded"]


class TestDesktopAuthenticationServiceSubmitCancelClose:
    """Responses and cancels reach only the current attempt; close ends it and publishes nothing more."""

    async def test_submit_authorization_response_completes_the_current_browser_attempt(
        self,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN a pasted response is submitted for the current browser attempt THEN sign-in completes and the list shows OAuth."""
        service: DesktopAuthenticationService = _service(store=credential_store, oauth_factory=oauth_factory)
        attempt_id: UUID = uuid4()
        publisher: RecordingPublisher = RecordingPublisher()
        await service.start(
            attempt_id=attempt_id,
            provider=ProviderName.ANTHROPIC,
            method="browser_authorization",
            api_key=None,
            publish=publisher.record,
        )
        await _wait_for_stage(publisher=publisher, stage="browser_authorization")
        state: str = _state_from_publisher(publisher=publisher)

        await service.submit_authorization_response(
            attempt_id=attempt_id,
            authorization_response=f"pasted-service-code#{state}",
        )
        await _wait_for_terminal(publisher=publisher)

        assert publisher.stages() == ["browser_authorization", "succeeded"]
        listed: dict[ProviderName, ProviderAuthenticationDAO] = {
            row.provider: row for row in service.list_providers().providers
        }
        assert (listed[ProviderName.ANTHROPIC].state, listed[ProviderName.ANTHROPIC].auth_type) == (
            "signed_in",
            AuthType.OAUTH,
        )

    async def test_submit_authorization_response_refuses_an_unknown_attempt_with_sign_in_not_found(
        self,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN a response names an attempt that is not current THEN it is refused with sign_in_not_found."""
        service: DesktopAuthenticationService = _service(store=credential_store, oauth_factory=oauth_factory)

        with pytest.raises(DesktopRequestError) as refused:
            await service.submit_authorization_response(
                attempt_id=uuid4(),
                authorization_response="pasted-for-nobody",
            )

        assert refused.value.error.code == "sign_in_not_found"
        assert refused.value.error.message == "No browser sign-in is waiting for a response."

    async def test_cancel_with_an_unknown_attempt_id_is_a_no_op_and_leaves_the_current_attempt_running(
        self,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN cancel names an attempt that is not current THEN nothing is cancelled and the current attempt still waits."""
        service: DesktopAuthenticationService = _service(store=credential_store, oauth_factory=oauth_factory)
        publisher: RecordingPublisher = RecordingPublisher()
        await service.start(
            attempt_id=uuid4(),
            provider=ProviderName.ANTHROPIC,
            method="browser_authorization",
            api_key=None,
            publish=publisher.record,
        )
        await _wait_for_stage(publisher=publisher, stage="browser_authorization")

        await service.cancel(attempt_id=uuid4())

        state: str = _state_from_publisher(publisher=publisher)
        await service.submit_authorization_response(
            attempt_id=publisher.updates[0].attempt_id,
            authorization_response=f"still-waiting#{state}",
        )
        await _wait_for_terminal(publisher=publisher)
        assert publisher.stages() == ["browser_authorization", "succeeded"]

    async def test_cancel_with_the_current_attempt_id_stops_it_and_lets_a_new_start_run(
        self,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN cancel names the current attempt THEN it ends with nothing published, and a new start is accepted."""
        service: DesktopAuthenticationService = _service(store=credential_store, oauth_factory=oauth_factory)
        attempt_id: UUID = uuid4()
        publisher: RecordingPublisher = RecordingPublisher()
        await service.start(
            attempt_id=attempt_id,
            provider=ProviderName.ANTHROPIC,
            method="browser_authorization",
            api_key=None,
            publish=publisher.record,
        )
        await _wait_for_stage(publisher=publisher, stage="browser_authorization")
        delivered_before_cancel: list[str] = publisher.stages()

        await service.cancel(attempt_id=attempt_id)
        replacement: RecordingPublisher = RecordingPublisher()
        await service.start(
            attempt_id=uuid4(),
            provider=ProviderName.KIMI_FOR_CODING,
            method="api_key",
            api_key="kimi-after-cancel",
            publish=replacement.record,
        )
        await _wait_for_terminal(publisher=replacement)

        assert publisher.stages() == delivered_before_cancel
        assert replacement.stages() == ["succeeded"]

    async def test_close_cancels_the_current_attempt_and_publishes_nothing_more(
        self,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN the service closes during a waiting attempt THEN no update follows and a second close is a no-op."""
        service: DesktopAuthenticationService = _service(store=credential_store, oauth_factory=oauth_factory)
        publisher: RecordingPublisher = RecordingPublisher()
        await service.start(
            attempt_id=uuid4(),
            provider=ProviderName.ANTHROPIC,
            method="browser_authorization",
            api_key=None,
            publish=publisher.record,
        )
        await _wait_for_stage(publisher=publisher, stage="browser_authorization")
        delivered_before_close: list[str] = publisher.stages()

        redirect_uri: str = publisher.updates[0].redirect_uri or ""
        port: int = urlsplit(redirect_uri).port or 0

        await service.close()
        await service.close()

        assert publisher.stages() == delivered_before_close
        assert ProviderName.ANTHROPIC not in credential_store.load().providers
        rebound: socket.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            rebound.bind(("127.0.0.1", port))
        finally:
            rebound.close()
        replacement: RecordingPublisher = RecordingPublisher()
        await service.start(
            attempt_id=uuid4(),
            provider=ProviderName.KIMI_FOR_CODING,
            method="api_key",
            api_key="kimi-after-close",
            publish=replacement.record,
        )
        await _wait_for_terminal(publisher=replacement)
        assert replacement.stages() == ["succeeded"]


class TestDesktopAuthenticationServiceCreateDefault:
    """The default service reads the same credentials file the resolver reads."""

    async def test_create_default_lists_a_key_saved_in_the_default_store(
        self,
        credential_store: CredentialStore,
    ) -> None:
        """WHEN a key is saved in the default store THEN create_default's provider list shows it signed in."""
        credential_store.persist(
            cred=CredentialDAO(
                provider=ProviderName.KIMI_FOR_CODING,
                auth_type=AuthType.API_KEY,
                access_token="kimi-default-store-key",
            )
        )

        service: DesktopAuthenticationService = DesktopAuthenticationService.create_default()
        listed: dict[ProviderName, ProviderAuthenticationDAO] = {
            row.provider: row for row in service.list_providers().providers
        }

        assert listed[ProviderName.KIMI_FOR_CODING].state == "signed_in"
        assert listed[ProviderName.OPENAI].methods == [
            "browser_authorization",
            "device_authorization",
            "api_key",
        ]
