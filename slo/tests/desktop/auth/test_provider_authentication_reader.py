"""Tests for the §4.1 provider status and sign-in method order (113.a.2.8 §4.1, §9.3)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.auth.credential_dao import AuthType, CredentialDAO, CredentialSource, ProviderName
from src.auth.credential_resolver import CredentialResolver
from src.auth.credential_store import CredentialStore
from src.auth.provider_directory import PROVIDER_DISPLAY_NAMES
from src.desktop.auth.dao import ProviderAuthenticationDAO, ProviderAuthenticationListDAO, SignInMethod
from src.desktop.auth.status import ProviderAuthenticationReader
from src.desktop.protocol import DesktopRequestError
from tests.desktop.auth.conftest import FauxIdentityOAuthFactory

BLANK_OPENROUTER_NOTICE: str = "SLO_OPENROUTER_API_KEY is set but blank. Unset it or set a key."
CREDENTIALS_UNREADABLE_MESSAGE: str = "The Slo credentials file cannot be read."


def _row_for(*, listing: ProviderAuthenticationListDAO, provider: ProviderName) -> ProviderAuthenticationDAO:
    """Return the one status row for a provider.

    Args:
        listing (ProviderAuthenticationListDAO): The listing to search.
        provider (ProviderName): Provider whose row is wanted.

    Returns:
        ProviderAuthenticationDAO: The matching row.
    """
    return next(row for row in listing.providers if row.provider is provider)


class TestProviderAuthenticationReaderMethodsFor:
    """Sign-in methods offered per provider, in the order §4.1 fixes."""

    def test_methods_for_lists_browser_then_device_then_api_key_when_provider_has_both_oauth_flows(
        self, credential_store: CredentialStore, oauth_factory: FauxIdentityOAuthFactory
    ) -> None:
        """WHEN OpenAI is asked THEN it offers browser, device and API key in that order."""
        reader: ProviderAuthenticationReader = ProviderAuthenticationReader(
            store=credential_store, oauth_factory=oauth_factory
        )

        methods: list[SignInMethod] = reader.methods_for(provider=ProviderName.OPENAI)

        assert methods == ["browser_authorization", "device_authorization", "api_key"]

    def test_methods_for_lists_browser_then_api_key_when_provider_has_no_device_flow(
        self, credential_store: CredentialStore, oauth_factory: FauxIdentityOAuthFactory
    ) -> None:
        """WHEN Anthropic is asked THEN it offers browser and API key, with no device flow."""
        reader: ProviderAuthenticationReader = ProviderAuthenticationReader(
            store=credential_store, oauth_factory=oauth_factory
        )

        methods: list[SignInMethod] = reader.methods_for(provider=ProviderName.ANTHROPIC)

        assert methods == ["browser_authorization", "api_key"]

    @pytest.mark.parametrize("provider", [ProviderName.KIMI_FOR_CODING, ProviderName.OPENROUTER])
    def test_methods_for_lists_only_api_key_when_provider_has_no_oauth_flow(
        self,
        provider: ProviderName,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN Kimi or OpenRouter is asked THEN API key is the only method."""
        reader: ProviderAuthenticationReader = ProviderAuthenticationReader(
            store=credential_store, oauth_factory=oauth_factory
        )

        methods: list[SignInMethod] = reader.methods_for(provider=provider)

        assert methods == ["api_key"]


class TestProviderAuthenticationReaderRead:
    """Status rows per provider, following the §4.1 precedence."""

    def test_read_lists_every_provider_signed_out_in_display_order_when_store_is_empty(
        self, credential_store: CredentialStore, oauth_factory: FauxIdentityOAuthFactory
    ) -> None:
        """WHEN nothing is saved THEN every provider is signed_out, in PROVIDER_DISPLAY_NAMES order."""
        reader: ProviderAuthenticationReader = ProviderAuthenticationReader(
            store=credential_store, oauth_factory=oauth_factory
        )

        listing: ProviderAuthenticationListDAO = reader.read()

        assert [(row.provider, row.display_name) for row in listing.providers] == list(PROVIDER_DISPLAY_NAMES)
        assert {row.state for row in listing.providers} == {"signed_out"}
        assert all(row.source is None and row.subject is None for row in listing.providers)

    def test_read_reports_signed_in_api_key_from_store_when_api_key_is_saved(
        self, credential_store: CredentialStore, oauth_factory: FauxIdentityOAuthFactory
    ) -> None:
        """WHEN a Kimi API key is saved THEN its row is signed_in from the store as an api_key."""
        credential_store.persist(
            cred=CredentialDAO(
                provider=ProviderName.KIMI_FOR_CODING,
                auth_type=AuthType.API_KEY,
                access_token="kimi-saved-key",
            )
        )
        reader: ProviderAuthenticationReader = ProviderAuthenticationReader(
            store=credential_store, oauth_factory=oauth_factory
        )

        row: ProviderAuthenticationDAO = _row_for(
            listing=reader.read(), provider=ProviderName.KIMI_FOR_CODING
        )

        assert (row.state, row.source, row.auth_type) == (
            "signed_in",
            CredentialSource.STORE,
            AuthType.API_KEY,
        )
        assert row.subject is None

    def test_read_reports_signed_in_oauth_with_subject_when_oauth_credential_is_saved(
        self, credential_store: CredentialStore, oauth_factory: FauxIdentityOAuthFactory
    ) -> None:
        """WHEN an OpenAI OAuth credential with a subject is saved THEN its row shows the subject and type."""
        credential_store.persist(
            cred=CredentialDAO(
                provider=ProviderName.OPENAI,
                auth_type=AuthType.OAUTH,
                access_token="openai-access",
                refresh_token="openai-refresh",
                subject="ada@example.com",
            )
        )
        reader: ProviderAuthenticationReader = ProviderAuthenticationReader(
            store=credential_store, oauth_factory=oauth_factory
        )

        row: ProviderAuthenticationDAO = _row_for(listing=reader.read(), provider=ProviderName.OPENAI)

        assert row.state == "signed_in"
        assert (row.source, row.auth_type, row.subject) == (
            CredentialSource.STORE,
            AuthType.OAUTH,
            "ada@example.com",
        )

    def test_read_reports_environment_source_when_environment_variable_is_set(
        self,
        monkeypatch: pytest.MonkeyPatch,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN SLO_OPENROUTER_API_KEY holds a key THEN OpenRouter is signed_in from the environment, not the store."""
        monkeypatch.setenv(name="SLO_OPENROUTER_API_KEY", value="env-openrouter-key")
        reader: ProviderAuthenticationReader = ProviderAuthenticationReader(
            store=credential_store, oauth_factory=oauth_factory
        )

        row: ProviderAuthenticationDAO = _row_for(listing=reader.read(), provider=ProviderName.OPENROUTER)

        assert (row.state, row.source, row.auth_type) == (
            "signed_in",
            CredentialSource.ENVIRONMENT,
            AuthType.API_KEY,
        )
        assert row.notice is None

    def test_read_reports_expired_when_stored_row_is_past_its_expiry(
        self, credential_store: CredentialStore, oauth_factory: FauxIdentityOAuthFactory
    ) -> None:
        """WHEN the stored OpenAI row has passed its expiry THEN its row is expired and keeps the expiry time."""
        expired_at: datetime = datetime.now(timezone.utc) - timedelta(hours=1)
        credential_store.persist(
            cred=CredentialDAO(
                provider=ProviderName.OPENAI,
                auth_type=AuthType.OAUTH,
                access_token="openai-expired-access",
                refresh_token="openai-expired-refresh",
                expires_at=expired_at,
                subject="grace@example.com",
            )
        )
        reader: ProviderAuthenticationReader = ProviderAuthenticationReader(
            store=credential_store, oauth_factory=oauth_factory
        )

        row: ProviderAuthenticationDAO = _row_for(listing=reader.read(), provider=ProviderName.OPENAI)

        assert (row.state, row.source, row.expires_at) == ("expired", CredentialSource.STORE, expired_at)
        assert row.subject == "grace@example.com"

    def test_read_reports_signed_out_with_notice_when_openrouter_environment_variable_is_blank(
        self,
        monkeypatch: pytest.MonkeyPatch,
        credential_store: CredentialStore,
        oauth_factory: FauxIdentityOAuthFactory,
    ) -> None:
        """WHEN SLO_OPENROUTER_API_KEY is blank THEN OpenRouter is signed_out from the environment with the notice."""
        monkeypatch.setenv(name="SLO_OPENROUTER_API_KEY", value="   ")
        reader: ProviderAuthenticationReader = ProviderAuthenticationReader(
            store=credential_store, oauth_factory=oauth_factory
        )

        row: ProviderAuthenticationDAO = _row_for(listing=reader.read(), provider=ProviderName.OPENROUTER)

        assert (row.state, row.source, row.notice) == (
            "signed_out",
            CredentialSource.ENVIRONMENT,
            BLANK_OPENROUTER_NOTICE,
        )

    def test_read_reports_signed_out_without_notice_when_legacy_claude_file_holds_a_malformed_token(
        self, credential_store: CredentialStore, oauth_factory: FauxIdentityOAuthFactory
    ) -> None:
        """WHEN the legacy Claude file holds a non-text token THEN Anthropic is signed_out with no OpenRouter notice.

        The resolver raises ValueError for that file too. Only a blank SLO_OPENROUTER_API_KEY may produce
        the OpenRouter notice, and only on the OpenRouter row.
        """
        legacy_path: Path = CredentialResolver._CLAUDE_CREDENTIALS_PATH
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        legacy_path.write_text(json.dumps({"claudeAiOauth": {"accessToken": 5}}), encoding="utf-8")
        reader: ProviderAuthenticationReader = ProviderAuthenticationReader(
            store=credential_store, oauth_factory=oauth_factory
        )

        row: ProviderAuthenticationDAO = _row_for(listing=reader.read(), provider=ProviderName.ANTHROPIC)

        assert (row.state, row.source, row.notice) == ("signed_out", None, None)

    def test_read_raises_credential_store_unavailable_when_credentials_file_is_corrupt(
        self, credential_store: CredentialStore, oauth_factory: FauxIdentityOAuthFactory
    ) -> None:
        """WHEN authentication.json is not valid JSON THEN read raises credential_store_unavailable."""
        credential_store.path.parent.mkdir(parents=True, exist_ok=True)
        credential_store.path.write_text("{not valid json", encoding="utf-8")
        reader: ProviderAuthenticationReader = ProviderAuthenticationReader(
            store=credential_store, oauth_factory=oauth_factory
        )

        with pytest.raises(DesktopRequestError) as raised:
            reader.read()

        assert raised.value.error.code == "credential_store_unavailable"
        assert raised.value.error.message == CREDENTIALS_UNREADABLE_MESSAGE
