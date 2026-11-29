"""Tests for one sign-in attempt: API key, OpenRouter, browser, device, failures, ordering and cancel (113.a.2.8 §4, §5, §9.3)."""

from __future__ import annotations

import asyncio
import logging
import socket
import stat
from collections.abc import Callable
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import aiohttp
import pytest
from pydantic import ValidationError

from src.agents.model_catalog.dao import CatalogRefreshResultDAO
from src.auth.credential_dao import AuthType, CredentialDAO, ProviderName
from src.auth.credential_store import CredentialStore
from src.auth.openrouter_authentication import OpenRouterAuthenticationService
from src.desktop.auth.attempt import SignInAttempt
from src.auth.oauth_errors import OAuthDeviceAuthorizationDeniedError
from src.desktop.auth.dao import SignInMethod, SignInUpdateDAO
from src.desktop.protocol import DesktopRequestError
from tests.desktop.auth.conftest import (
    FailingPublisher,
    FauxIdentityOAuthFactory,
    RecordingPublisher,
    ScriptedCatalogService,
    scripted_openrouter_factory,
)

OPENROUTER_REJECTED_MESSAGE: str = "OpenRouter key was rejected. Check /auth or SLO_OPENROUTER_API_KEY."
OPENROUTER_VERIFIED_MESSAGE: str = "Key verified; catalog checked."
VERIFYING_MESSAGE: str = "Verifying OpenRouter key…"


def _refused_openrouter_factory() -> OpenRouterAuthenticationService:
    """Fail loudly when a non-OpenRouter attempt reaches for the OpenRouter service.

    Raises:
        AssertionError: Always. The attempt would then publish failed instead of succeeded.
    """
    raise AssertionError("the OpenRouter service must not run for this provider")


def _catalog_ok() -> ScriptedCatalogService:
    """Return a catalog stub that reports a refreshed catalog.

    Returns:
        ScriptedCatalogService: Stub answering refreshed with the verified-message copy.
    """
    return ScriptedCatalogService(
        result=CatalogRefreshResultDAO(
            status="refreshed", catalog_generation=1, safe_message=OPENROUTER_VERIFIED_MESSAGE
        )
    )


def _attempt(
    *,
    provider: ProviderName,
    method: SignInMethod,
    publisher: RecordingPublisher | FailingPublisher,
    store: CredentialStore,
    oauth_factory: FauxIdentityOAuthFactory,
    api_key: str | None = None,
    openrouter_factory: Callable[[], OpenRouterAuthenticationService] = _refused_openrouter_factory,
) -> SignInAttempt:
    """Build one started-ready attempt over the real store and flows.

    Args:
        provider (ProviderName): Provider the attempt signs in to.
        method (SignInMethod): Method the attempt uses.
        publisher (RecordingPublisher | FailingPublisher): Receives each delivered update.
        store (CredentialStore): Real credential store.
        oauth_factory (FauxIdentityOAuthFactory): Real-flow factory.
        api_key (str | None, optional): Typed key for api_key attempts. Defaults to None.
        openrouter_factory (Callable[[], OpenRouterAuthenticationService], optional): OpenRouter service
            builder. Defaults to a builder that fails the test.

    Returns:
        SignInAttempt: An attempt that has not started yet.
    """
    return SignInAttempt(
        attempt_id=uuid4(),
        provider=provider,
        method=method,
        api_key=api_key,
        store=store,
        oauth_factory=oauth_factory,
        openrouter_factory=openrouter_factory,
        publish=publisher.record,
    )


async def wait_for_stage(*, publisher: RecordingPublisher, stage: str) -> None:
    """Wait, with a bound, until the publisher has delivered a stage.

    Args:
        publisher (RecordingPublisher): The recorder to watch.
        stage (str): The stage to wait for.
    """
    async with asyncio.timeout(5.0):
        while stage not in publisher.stages():
            await asyncio.sleep(0.01)


async def wait_until_finished(*, attempt: SignInAttempt) -> None:
    """Wait, with a bound, until the attempt's run and delivery have both ended.

    Args:
        attempt (SignInAttempt): The attempt to watch.
    """
    async with asyncio.timeout(5.0):
        while not attempt.is_finished():
            await asyncio.sleep(0.01)


class TestSignInAttemptApiKeyDirectProvider:
    """A typed API key for Anthropic, OpenAI or Kimi is saved as typed, with no verification."""

    async def test_api_key_attempt_saves_key_as_typed_and_publishes_succeeded_when_provider_is_anthropic(
        self,
        publisher: RecordingPublisher,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN an Anthropic API key is started THEN the store keeps the key exactly as typed, the file is 0600, and succeeded says it is saved."""
        typed_key: str = " sk-ant-typed-key "
        attempt: SignInAttempt = _attempt(
            provider=ProviderName.ANTHROPIC,
            method="api_key",
            publisher=publisher,
            store=credential_store,
            oauth_factory=oauth_factory,
            api_key=typed_key,
        )

        attempt.start()
        await wait_until_finished(attempt=attempt)

        assert publisher.stages() == ["succeeded"]
        assert publisher.updates[0].message == "API key saved."
        saved: CredentialDAO = credential_store.load().providers[ProviderName.ANTHROPIC]
        assert (saved.auth_type, saved.access_token) == (AuthType.API_KEY, typed_key)
        assert stat.S_IMODE(credential_store.path.stat().st_mode) == 0o600

    async def test_api_key_attempt_never_runs_openrouter_service_when_provider_is_kimi(
        self,
        publisher: RecordingPublisher,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN a Kimi API key is started THEN it is saved directly and the OpenRouter service is never built."""
        attempt: SignInAttempt = _attempt(
            provider=ProviderName.KIMI_FOR_CODING,
            method="api_key",
            publisher=publisher,
            store=credential_store,
            oauth_factory=oauth_factory,
            api_key="kimi-typed-key",
        )

        attempt.start()
        await wait_until_finished(attempt=attempt)

        assert publisher.stages() == ["succeeded"]
        saved: CredentialDAO = credential_store.load().providers[ProviderName.KIMI_FOR_CODING]
        assert saved.access_token == "kimi-typed-key"


class TestSignInAttemptOpenRouter:
    """OpenRouter keys are saved only after OpenRouter verifies them."""

    async def test_openrouter_attempt_saves_key_and_publishes_verifying_then_succeeded_when_key_verifies(
        self,
        publisher: RecordingPublisher,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN OpenRouter accepts the key THEN verifying is published, the key is saved, the catalog is refreshed once, and succeeded carries the safe message."""
        catalog: ScriptedCatalogService = _catalog_ok()
        attempt: SignInAttempt = _attempt(
            provider=ProviderName.OPENROUTER,
            method="api_key",
            publisher=publisher,
            store=credential_store,
            oauth_factory=oauth_factory,
            api_key="sk-or-verified-key",
            openrouter_factory=scripted_openrouter_factory(
                store=credential_store, verifies_key=True, catalog=catalog
            ),
        )

        attempt.start()
        await wait_until_finished(attempt=attempt)

        assert publisher.stages() == ["verifying", "succeeded"]
        assert publisher.updates[0].message == VERIFYING_MESSAGE
        assert publisher.updates[1].message == OPENROUTER_VERIFIED_MESSAGE
        saved: CredentialDAO = credential_store.load().providers[ProviderName.OPENROUTER]
        assert saved.access_token == "sk-or-verified-key"
        assert catalog.refresh_calls == 1

    async def test_openrouter_attempt_saves_nothing_and_publishes_not_verified_when_key_is_rejected(
        self,
        publisher: RecordingPublisher,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN OpenRouter rejects the key THEN failed carries openrouter_not_verified and the safe copy, nothing is saved and the catalog is untouched."""
        catalog: ScriptedCatalogService = _catalog_ok()
        attempt: SignInAttempt = _attempt(
            provider=ProviderName.OPENROUTER,
            method="api_key",
            publisher=publisher,
            store=credential_store,
            oauth_factory=oauth_factory,
            api_key="sk-or-rejected-key",
            openrouter_factory=scripted_openrouter_factory(
                store=credential_store, verifies_key=False, catalog=catalog
            ),
        )

        attempt.start()
        await wait_until_finished(attempt=attempt)

        assert publisher.stages() == ["verifying", "failed"]
        failed: SignInUpdateDAO = publisher.updates[1]
        assert (failed.failure_code, failed.message) == (
            "openrouter_not_verified",
            OPENROUTER_REJECTED_MESSAGE,
        )
        assert ProviderName.OPENROUTER not in credential_store.load().providers
        assert catalog.refresh_calls == 0
        assert "sk-or-rejected-key" not in repr(publisher.updates)


SPEC_SIGN_IN_STAGES: tuple[str, ...] = (
    "browser_authorization",
    "device_authorization",
    "callback_unavailable",
    "verifying",
    "succeeded",
    "failed",
)
"""SignInStage values from 113.a.2.8 §9.5. The desktop drops any frame whose stage is outside this list."""

SPEC_FAILURE_CODES: tuple[str, ...] = (
    "state_mismatch",
    "callback_port_in_use",
    "device_unsupported",
    "device_expired",
    "device_denied",
    "device_failed",
    "token_rejected",
    "attempt_expired",
    "timed_out",
    "sign_in_failed",
    "openrouter_not_verified",
    "credential_store_unavailable",
    "helper_unavailable",
)
"""SignInFailureCode values from 113.a.2.8 §9.5. helper_unavailable is main's code; the helper never emits it."""

SPEC_UPDATE_FIELDS: frozenset[str] = frozenset(
    {
        "attempt_id",
        "provider",
        "method",
        "stage",
        "authorization_page_url",
        "redirect_uri",
        "user_code",
        "verification_uri",
        "expires_in_seconds",
        "subject",
        "message",
        "failure_code",
    }
)
"""Snake_case payload fields of an authentication_update, from 113.a.2.8 §9.3 and §9.6."""


def assert_wire_contract(*, update: SignInUpdateDAO, attempt_id: UUID) -> None:
    """Assert one update serialises to a payload the desktop parser accepts.

    Args:
        update (SignInUpdateDAO): The update as the attempt produced it.
        attempt_id (UUID): The attempt the update must belong to.
    """
    payload: dict[str, object] = update.model_dump(mode="json")
    assert set(payload) == SPEC_UPDATE_FIELDS
    assert payload["attempt_id"] == str(attempt_id)
    assert payload["stage"] in SPEC_SIGN_IN_STAGES
    assert payload["failure_code"] is None or payload["failure_code"] in SPEC_FAILURE_CODES
    assert (payload["stage"] == "failed") == (payload["failure_code"] is not None)
    expires_in_seconds: object = payload["expires_in_seconds"]
    assert expires_in_seconds is None or (isinstance(expires_in_seconds, int) and expires_in_seconds >= 1)


class TestSignInUpdateWireContract:
    """Every update the attempt emits is a frame the desktop parser accepts (113.a.2.8 §9.5, §9.6)."""

    def test_sign_in_update_rejects_expires_in_seconds_below_one(self) -> None:
        """WHEN a device update carries 0 seconds THEN the DAO refuses it, because the desktop drops such frames."""
        with pytest.raises(ValidationError):
            SignInUpdateDAO(
                attempt_id=uuid4(),
                provider=ProviderName.OPENAI,
                method="device_authorization",
                stage="device_authorization",
                expires_in_seconds=0,
            )

    async def test_every_emitted_update_matches_the_desktop_schema_when_api_key_and_openrouter_run(
        self,
        publisher: RecordingPublisher,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN the API key and OpenRouter attempts run THEN each update passes the wire contract for its own attempt."""
        api_key_attempt: SignInAttempt = _attempt(
            provider=ProviderName.ANTHROPIC,
            method="api_key",
            publisher=publisher,
            store=credential_store,
            oauth_factory=oauth_factory,
            api_key="sk-ant-wire-key",
        )
        api_key_attempt.start()
        await wait_until_finished(attempt=api_key_attempt)
        rejected_publisher: RecordingPublisher = RecordingPublisher()
        rejected_attempt: SignInAttempt = _attempt(
            provider=ProviderName.OPENROUTER,
            method="api_key",
            publisher=rejected_publisher,
            store=credential_store,
            oauth_factory=oauth_factory,
            api_key="sk-or-wire-key",
            openrouter_factory=scripted_openrouter_factory(
                store=credential_store, verifies_key=False, catalog=_catalog_ok()
            ),
        )
        rejected_attempt.start()
        await wait_until_finished(attempt=rejected_attempt)

        for update in publisher.updates:
            assert_wire_contract(update=update, attempt_id=api_key_attempt.attempt_id)
        for update in rejected_publisher.updates:
            assert_wire_contract(update=update, attempt_id=rejected_attempt.attempt_id)
        assert publisher.stages() == ["succeeded"]
        assert rejected_publisher.stages() == ["verifying", "failed"]


def _state_from(*, authorization_page_url: str) -> str:
    """Return the CSRF state the authorize URL carries, as the provider would echo it back.

    Args:
        authorization_page_url (str): The authorize URL main opens.

    Returns:
        str: The state query value.
    """
    return parse_qs(urlsplit(authorization_page_url).query)["state"][0]


async def wait_until_opened(*, oauth_factory: FauxIdentityOAuthFactory) -> None:
    """Wait, with a bound, until the flow has asked the browser opener to open the authorize page.

    The opener runs on a worker thread after the presentation, so a loopback request must wait for it
    to keep the open-once assertion deterministic.

    Args:
        oauth_factory (FauxIdentityOAuthFactory): The factory whose opener is recorded.
    """
    async with asyncio.timeout(5.0):
        while not oauth_factory.opened_urls:
            await asyncio.sleep(0.01)


async def send_loopback_callback(*, redirect_uri: str, state: str) -> int:
    """Deliver the provider's redirect to the loopback callback over real HTTP.

    Args:
        redirect_uri (str): The redirect URI the attempt published.
        state (str): The state from the authorize URL.

    Returns:
        int: The HTTP status the callback answered with.
    """
    async with aiohttp.ClientSession() as session:
        async with session.get(redirect_uri, params={"code": "loopback-code", "state": state}) as response:
            return response.status


class TestSignInAttemptBrowserAuthorization:
    """Browser sign-in: the page is presented once, and a loopback callback or a pasted response completes it."""

    async def test_browser_attempt_presents_page_then_saves_oauth_credential_when_loopback_callback_arrives(
        self,
        publisher: RecordingPublisher,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN the loopback callback receives the provider redirect THEN the page was opened once and the OAuth credential is saved with its subject."""
        attempt: SignInAttempt = _attempt(
            provider=ProviderName.ANTHROPIC,
            method="browser_authorization",
            publisher=publisher,
            store=credential_store,
            oauth_factory=oauth_factory,
        )

        attempt.start()
        await wait_for_stage(publisher=publisher, stage="browser_authorization")
        presented: SignInUpdateDAO = publisher.updates[0]
        await wait_until_opened(oauth_factory=oauth_factory)
        status: int = await send_loopback_callback(
            redirect_uri=presented.redirect_uri or "",
            state=_state_from(authorization_page_url=presented.authorization_page_url or ""),
        )
        await wait_until_finished(attempt=attempt)

        assert status == 200
        assert publisher.stages() == ["browser_authorization", "succeeded"]
        assert presented.authorization_page_url is not None
        assert presented.authorization_page_url.startswith("https://faux.example.com/oauth/authorize")
        assert presented.redirect_uri is not None
        assert presented.redirect_uri.startswith("http://127.0.0.1:")
        assert presented.redirect_uri.endswith("/callback")
        assert oauth_factory.opened_urls == [presented.authorization_page_url]
        assert publisher.updates[1].subject == "faux@example.com"
        assert publisher.updates[1].message == "Signed in."
        saved: CredentialDAO = credential_store.load().providers[ProviderName.ANTHROPIC]
        assert (saved.auth_type, saved.subject) == (AuthType.OAUTH, "faux@example.com")
        for update in publisher.updates:
            assert_wire_contract(update=update, attempt_id=attempt.attempt_id)

    async def test_browser_attempt_saves_oauth_credential_when_pasted_response_arrives(
        self,
        publisher: RecordingPublisher,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN a pasted code#state response is accepted THEN the attempt completes from it and saves the OAuth credential."""
        attempt: SignInAttempt = _attempt(
            provider=ProviderName.OPENAI,
            method="browser_authorization",
            publisher=publisher,
            store=credential_store,
            oauth_factory=oauth_factory,
        )

        attempt.start()
        await wait_for_stage(publisher=publisher, stage="browser_authorization")
        state: str = _state_from(authorization_page_url=publisher.updates[0].authorization_page_url or "")
        attempt.accept_authorization_response(authorization_response=f"pasted-code#{state}")
        await wait_until_finished(attempt=attempt)

        assert publisher.stages() == ["browser_authorization", "succeeded"]
        assert publisher.updates[1].subject == "faux@example.com"
        assert credential_store.load().providers[ProviderName.OPENAI].auth_type is AuthType.OAUTH

    async def test_browser_attempt_refuses_second_response_with_already_submitted_when_one_was_accepted(
        self,
        publisher: RecordingPublisher,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN a second response arrives before the first is consumed THEN it is refused with authorization_response_already_submitted."""
        attempt: SignInAttempt = _attempt(
            provider=ProviderName.ANTHROPIC,
            method="browser_authorization",
            publisher=publisher,
            store=credential_store,
            oauth_factory=oauth_factory,
        )
        attempt.start()
        await wait_for_stage(publisher=publisher, stage="browser_authorization")

        attempt.accept_authorization_response(authorization_response="first-code")
        with pytest.raises(DesktopRequestError) as refused:
            attempt.accept_authorization_response(authorization_response="second-code")

        assert refused.value.error.code == "authorization_response_already_submitted"
        assert refused.value.error.message == "A response was already submitted for this sign-in."
        await wait_until_finished(attempt=attempt)

    async def test_browser_attempt_publishes_callback_unavailable_and_accepts_paste_when_callback_deadline_passes(
        self,
        publisher: RecordingPublisher,
        credential_store: CredentialStore,
    ) -> None:
        """WHEN the loopback deadline passes with no callback THEN callback_unavailable is published and a later paste still completes sign-in."""
        short_callback_factory: FauxIdentityOAuthFactory = FauxIdentityOAuthFactory(
            callback_timeout_seconds=0.2,
            manual_timeout_seconds=5.0,
        )
        attempt: SignInAttempt = _attempt(
            provider=ProviderName.ANTHROPIC,
            method="browser_authorization",
            publisher=publisher,
            store=credential_store,
            oauth_factory=short_callback_factory,
        )
        attempt.start()
        await wait_for_stage(publisher=publisher, stage="callback_unavailable")
        state: str = _state_from(authorization_page_url=publisher.updates[0].authorization_page_url or "")

        attempt.accept_authorization_response(authorization_response=f"late-code#{state}")
        await wait_until_finished(attempt=attempt)

        assert publisher.stages() == ["browser_authorization", "callback_unavailable", "succeeded"]
        assert publisher.updates[1].message is None
        for update in publisher.updates:
            assert_wire_contract(update=update, attempt_id=attempt.attempt_id)
        assert credential_store.load().providers[ProviderName.ANTHROPIC].auth_type is AuthType.OAUTH

    async def test_browser_attempt_fails_with_attempt_expired_when_whole_attempt_deadline_passes(
        self,
        publisher: RecordingPublisher,
        credential_store: CredentialStore,
    ) -> None:
        """WHEN the whole-attempt deadline passes THEN failed carries attempt_expired and nothing is saved."""
        expiring_factory: FauxIdentityOAuthFactory = FauxIdentityOAuthFactory(
            callback_timeout_seconds=5.0,
            manual_timeout_seconds=0.2,
        )
        attempt: SignInAttempt = _attempt(
            provider=ProviderName.ANTHROPIC,
            method="browser_authorization",
            publisher=publisher,
            store=credential_store,
            oauth_factory=expiring_factory,
        )

        attempt.start()
        await wait_until_finished(attempt=attempt)

        failed: SignInUpdateDAO = publisher.updates[-1]
        assert (failed.stage, failed.failure_code) == ("failed", "attempt_expired")
        assert failed.message == "Sign-in was not completed in time. Use Back to start a new attempt."
        for update in publisher.updates:
            assert_wire_contract(update=update, attempt_id=attempt.attempt_id)
        assert ProviderName.ANTHROPIC not in credential_store.load().providers


class TestSignInAttemptDeviceAuthorization:
    """Device sign-in: the code and page are presented, and completion saves the credential."""

    async def test_device_attempt_presents_code_and_page_then_saves_oauth_credential_when_provider_completes(
        self,
        publisher: RecordingPublisher,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN the device flow completes THEN the code and page were presented, nothing was opened, and the credential is saved."""
        attempt: SignInAttempt = _attempt(
            provider=ProviderName.OPENAI,
            method="device_authorization",
            publisher=publisher,
            store=credential_store,
            oauth_factory=oauth_factory,
        )

        attempt.start()
        await wait_until_finished(attempt=attempt)

        presented: SignInUpdateDAO = publisher.updates[0]
        assert publisher.stages() == ["device_authorization", "succeeded"]
        assert (presented.user_code, presented.verification_uri, presented.expires_in_seconds) == (
            "ABCD-EFGH",
            "https://example.test/device",
            30,
        )
        assert presented.authorization_page_url == "https://example.test/device"
        assert presented.redirect_uri is None
        assert oauth_factory.opened_urls == []
        assert publisher.updates[1].subject == "device@example.com"
        saved: CredentialDAO = credential_store.load().providers[ProviderName.OPENAI]
        assert (saved.auth_type, saved.subject) == (AuthType.OAUTH, "device@example.com")
        for update in publisher.updates:
            assert_wire_contract(update=update, attempt_id=attempt.attempt_id)

    async def test_device_attempt_fails_with_device_denied_when_provider_denies_the_code(
        self,
        publisher: RecordingPublisher,
        credential_store: CredentialStore,
    ) -> None:
        """WHEN the provider denies the device code THEN failed carries device_denied and the §5 copy, and nothing is saved."""
        denying_factory: FauxIdentityOAuthFactory = FauxIdentityOAuthFactory(
            device_results=[OAuthDeviceAuthorizationDeniedError(provider=ProviderName.OPENAI)],
        )
        attempt: SignInAttempt = _attempt(
            provider=ProviderName.OPENAI,
            method="device_authorization",
            publisher=publisher,
            store=credential_store,
            oauth_factory=denying_factory,
        )

        attempt.start()
        await wait_until_finished(attempt=attempt)

        failed: SignInUpdateDAO = publisher.updates[-1]
        assert (failed.stage, failed.failure_code) == ("failed", "device_denied")
        assert failed.message == "Device sign-in was denied. Use Back to retry."
        for update in publisher.updates:
            assert_wire_contract(update=update, attempt_id=attempt.attempt_id)
        assert ProviderName.OPENAI not in credential_store.load().providers

    async def test_device_attempt_refuses_pasted_response_with_not_found_when_no_browser_sign_in_waits(
        self,
        publisher: RecordingPublisher,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN a response is pasted into a device attempt THEN it is refused with sign_in_not_found and its copy."""
        attempt: SignInAttempt = _attempt(
            provider=ProviderName.OPENAI,
            method="device_authorization",
            publisher=publisher,
            store=credential_store,
            oauth_factory=oauth_factory,
        )
        attempt.start()

        with pytest.raises(DesktopRequestError) as refused:
            attempt.accept_authorization_response(authorization_response="pasted-code")

        assert refused.value.error.code == "sign_in_not_found"
        assert refused.value.error.message == "No browser sign-in is waiting for a response."
        await wait_until_finished(attempt=attempt)


class TestSignInAttemptCredentialStoreFailure:
    """A store that cannot save the credential fails the attempt with credential_store_unavailable and saves nothing."""

    async def test_api_key_attempt_publishes_credential_store_unavailable_and_keeps_corrupt_file_when_file_is_corrupt(
        self,
        publisher: RecordingPublisher,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN authentication.json is corrupt THEN failed carries credential_store_unavailable and the corrupt file is left as it was."""
        credential_store.path.parent.mkdir(parents=True, exist_ok=True)
        credential_store.path.write_text("{corrupt", encoding="utf-8")
        attempt: SignInAttempt = _attempt(
            provider=ProviderName.ANTHROPIC,
            method="api_key",
            publisher=publisher,
            store=credential_store,
            oauth_factory=oauth_factory,
            api_key="sk-ant-into-corrupt-file",
        )

        attempt.start()
        await wait_until_finished(attempt=attempt)

        failed: SignInUpdateDAO = publisher.updates[-1]
        assert (failed.stage, failed.failure_code) == ("failed", "credential_store_unavailable")
        assert failed.message == "Slo could not save the credential. Check the Slo credentials file."
        for update in publisher.updates:
            assert_wire_contract(update=update, attempt_id=attempt.attempt_id)
        assert credential_store.path.read_text(encoding="utf-8") == "{corrupt"

    async def test_api_key_attempt_publishes_credential_store_unavailable_when_store_directory_is_a_file(
        self,
        publisher: RecordingPublisher,
        oauth_factory: FauxIdentityOAuthFactory,
        tmp_path: Path,
    ) -> None:
        """WHEN the credentials directory cannot be created THEN the real OSError becomes credential_store_unavailable."""
        blocker: Path = tmp_path / "blocked"
        blocker.write_text("a regular file where the credentials directory must be", encoding="utf-8")
        blocked_store: CredentialStore = CredentialStore(path=blocker / "authentication.json")
        attempt: SignInAttempt = _attempt(
            provider=ProviderName.ANTHROPIC,
            method="api_key",
            publisher=publisher,
            store=blocked_store,
            oauth_factory=oauth_factory,
            api_key="sk-ant-into-blocked-dir",
        )

        attempt.start()
        await wait_until_finished(attempt=attempt)

        assert (publisher.updates[-1].stage, publisher.updates[-1].failure_code) == (
            "failed",
            "credential_store_unavailable",
        )
        assert blocker.read_text(encoding="utf-8").startswith("a regular file")
        for update in publisher.updates:
            assert_wire_contract(update=update, attempt_id=attempt.attempt_id)


class TestSignInAttemptCancelAndDelivery:
    """Cancel ends both tasks, frees the loopback port and publishes nothing afterwards; a failed delivery ends delivery."""

    async def test_cancel_publishes_nothing_after_it_returns_and_frees_the_callback_port(
        self,
        publisher: RecordingPublisher,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN a waiting browser attempt is cancelled THEN no update follows, the attempt is finished, and its loopback port binds again."""
        attempt: SignInAttempt = _attempt(
            provider=ProviderName.ANTHROPIC,
            method="browser_authorization",
            publisher=publisher,
            store=credential_store,
            oauth_factory=oauth_factory,
        )
        attempt.start()
        await wait_for_stage(publisher=publisher, stage="browser_authorization")
        redirect_uri: str = publisher.updates[0].redirect_uri or ""
        port: int = urlsplit(redirect_uri).port or 0
        delivered_before_cancel: int = len(publisher.updates)

        await attempt.cancel()
        delivered_at_return: int = len(publisher.updates)
        for _ in range(5):
            await asyncio.sleep(0)

        assert delivered_at_return == delivered_before_cancel
        assert len(publisher.updates) == delivered_at_return
        assert attempt.is_finished()
        assert ProviderName.ANTHROPIC not in credential_store.load().providers
        rebound: socket.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            rebound.bind(("127.0.0.1", port))
        finally:
            rebound.close()

    async def test_publisher_failure_is_logged_by_type_name_and_later_updates_are_not_delivered(
        self,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """WHEN the first delivery fails THEN the failure is logged by exception type only, delivery stops, and the completed sign-in is still saved."""
        failing_publisher: FailingPublisher = FailingPublisher()
        attempt: SignInAttempt = _attempt(
            provider=ProviderName.ANTHROPIC,
            method="browser_authorization",
            publisher=failing_publisher,
            store=credential_store,
            oauth_factory=oauth_factory,
        )
        attempt.start()
        await wait_until_opened(oauth_factory=oauth_factory)
        state: str = _state_from(authorization_page_url=oauth_factory.opened_urls[0])

        attempt.accept_authorization_response(authorization_response=f"pasted-code#{state}")
        await wait_until_finished(attempt=attempt)

        failure_records: list[logging.LogRecord] = [
            record for record in caplog.records if record.getMessage() == "Sign-in update delivery failed."
        ]
        assert [getattr(record, "error_type") for record in failure_records] == ["RuntimeError"]
        assert failing_publisher.calls == 1
        assert "publisher-transport-sentinel" not in caplog.text
        assert credential_store.load().providers[ProviderName.ANTHROPIC].auth_type is AuthType.OAUTH


class TestSignInAttemptSecretsStayOutOfLogs:
    """No key, pasted response or authorize URL appears in log output (113.a.2.8 §5, A12)."""

    async def test_logs_contain_no_key_response_or_authorize_url_when_api_key_and_browser_attempts_run(
        self,
        publisher: RecordingPublisher,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """WHEN an API key attempt and a pasted browser attempt complete THEN the logs hold neither secret nor the authorize URL."""
        caplog.set_level(logging.DEBUG)
        capsys.readouterr()
        api_key_attempt: SignInAttempt = _attempt(
            provider=ProviderName.OPENAI,
            method="api_key",
            publisher=publisher,
            store=credential_store,
            oauth_factory=oauth_factory,
            api_key="sk-secret-api-key-a12",
        )
        api_key_attempt.start()
        await wait_until_finished(attempt=api_key_attempt)

        browser_publisher: RecordingPublisher = RecordingPublisher()
        browser_attempt: SignInAttempt = _attempt(
            provider=ProviderName.ANTHROPIC,
            method="browser_authorization",
            publisher=browser_publisher,
            store=credential_store,
            oauth_factory=oauth_factory,
        )
        browser_attempt.start()
        await wait_for_stage(publisher=browser_publisher, stage="browser_authorization")
        authorize_url: str = browser_publisher.updates[0].authorization_page_url or ""
        state: str = _state_from(authorization_page_url=authorize_url)
        browser_attempt.accept_authorization_response(
            authorization_response=f"pasted-secret-code-a12#{state}"
        )
        await wait_until_finished(attempt=browser_attempt)

        assert publisher.stages() == ["succeeded"]
        assert browser_publisher.stages() == ["browser_authorization", "succeeded"]
        emitted: str = capsys.readouterr().err + caplog.text
        assert "sk-secret-api-key-a12" not in emitted
        assert "pasted-secret-code-a12" not in emitted
        assert state not in emitted
        assert authorize_url not in emitted
