"""Call-time OAuth provider configuration for built-in connector profiles."""

from __future__ import annotations

from config.cfg import cfg
from src.connectors.dao import OAuthProviderConfigDAO
from src.connectors.errors import ConnectorConfigError


class OAuthProviderRegistry:
    """Build a provider's OAuth settings from current configuration at call time."""

    def get_provider_config(self, *, provider_key: str) -> OAuthProviderConfigDAO:
        """Return a validated provider profile without retaining client credentials.

        WHO: Connector adapters request a profile immediately before OAuth begins.
        WHEN: After descriptor eligibility and before creating a loopback listener.

        Args:
            provider_key (str): Canonical key of the provider profile to load.

        Returns:
            OAuthProviderConfigDAO: Provider endpoints and current OAuth client settings.

        Raises:
            ConnectorConfigError: The provider is unknown or its client ID is not configured.
        """
        provider_config_builders = {"google": self._build_google_provider_config}
        provider_config_builder = provider_config_builders.get(provider_key)
        if provider_config_builder is None:
            raise ConnectorConfigError("unknown_oauth_provider")
        return provider_config_builder()

    @staticmethod
    def _build_google_provider_config() -> OAuthProviderConfigDAO:
        """Build the Google Desktop PKCE profile from current environment values."""
        client_id: str | None = cfg("SLO_GOOGLE_OAUTH_CLIENT_ID")
        if not client_id:
            raise ConnectorConfigError("oauth_client_id_missing")
        client_secret: str | None = cfg("SLO_GOOGLE_OAUTH_CLIENT_SECRET")
        return OAuthProviderConfigDAO(
            provider_key="google",
            authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
            token_url="https://oauth2.googleapis.com/token",
            revoke_url="https://oauth2.googleapis.com/revoke",
            client_id=client_id,
            client_secret=client_secret,
            requires_client_secret=bool(client_secret),
            use_pkce=True,
            callback_port=0,
            callback_path="/callback",
            extra_authorize_params={"access_type": "offline", "prompt": "consent"},
        )
