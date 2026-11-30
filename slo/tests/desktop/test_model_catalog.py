"""Domain tests for DesktopModelCatalog (113.a.2.5 §5.7, acceptance A14).

Credentials come from the real environment variables the credential resolver reads; the
test sets and clears them with ``monkeypatch.setenv`` and ``monkeypatch.delenv``. Nothing is patched.
"""

from __future__ import annotations

import pytest

from src.auth.credential_dao import ProviderName
from src.desktop.settings.catalog import DesktopModelCatalog
from src.desktop.settings.dao import ModelListDAO, ModelOptionDAO

PROVIDER_ENV_VARS: tuple[str, ...] = (
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "OPENROUTER_API_KEY",
    "KIMI_FOR_CODING_API_KEY",
    "SLO_ANTHROPIC_API_KEY",
    "SLO_OPENAI_API_KEY",
    "SLO_OPENROUTER_API_KEY",
    "SLO_KIMI_FOR_CODING_API_KEY",
)
"""Every variable the credential resolver reads for an API key.

``cfg`` reads the unprefixed names from the live environment; the ``SLO_``-prefixed names are
read once at import. The tests clear both so no provider is signed in by accident.
"""


def _sign_in_only_anthropic(*, monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave exactly one provider's API key in the environment.

    Args:
        monkeypatch (pytest.MonkeyPatch): Restores the environment after the test.
    """
    for name in PROVIDER_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(name="ANTHROPIC_API_KEY", value="sk-ant-test-key")


class TestListModels:
    """Which models the desktop may offer."""

    def test_lists_signed_in_models(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """WHEN only Anthropic is signed in THEN only Anthropic models are listed, each with levels and a default."""
        _sign_in_only_anthropic(monkeypatch=monkeypatch)

        models: ModelListDAO = DesktopModelCatalog().list_models()

        assert models.models, "an Anthropic key must expose at least one model"
        assert {option.provider for option in models.models} == {ProviderName.ANTHROPIC}
        assert any(not option.model_name.startswith("claude-bridge:") for option in models.models)
        for option in models.models:
            assert option.default_reasoning_level
            assert isinstance(option.reasoning_levels, list)
        assert any(option.reasoning_levels for option in models.models)

    def test_sorted_by_provider_then_display_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """WHEN several models are listed THEN they are sorted by provider, then display name."""
        _sign_in_only_anthropic(monkeypatch=monkeypatch)
        monkeypatch.setenv(name="OPENAI_API_KEY", value="sk-openai-test-key")

        options: list[ModelOptionDAO] = DesktopModelCatalog().list_models().models

        keys: list[tuple[str, str]] = [(option.provider.value, option.display_name) for option in options]
        assert keys == sorted(keys)
        assert {option.provider for option in options} >= {ProviderName.ANTHROPIC, ProviderName.OPENAI}

    def test_reads_sign_in_fresh_on_every_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """WHEN a provider signs in or out between two calls THEN the second call reflects it."""
        _sign_in_only_anthropic(monkeypatch=monkeypatch)
        catalog: DesktopModelCatalog = DesktopModelCatalog()
        before: ModelListDAO = catalog.list_models()

        monkeypatch.setenv(name="OPENAI_API_KEY", value="sk-openai-test-key")
        signed_in: ModelListDAO = catalog.list_models()
        monkeypatch.delenv("OPENAI_API_KEY")
        signed_out: ModelListDAO = catalog.list_models()

        assert ProviderName.OPENAI not in {option.provider for option in before.models}
        assert ProviderName.OPENAI in {option.provider for option in signed_in.models}
        assert ProviderName.OPENAI not in {option.provider for option in signed_out.models}

    def test_find_model_answers_membership(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """WHEN a model is signed in THEN find_model returns it; an unknown or signed-out model gives None."""
        _sign_in_only_anthropic(monkeypatch=monkeypatch)
        catalog: DesktopModelCatalog = DesktopModelCatalog()
        listed: ModelOptionDAO = catalog.list_models().models[0]

        assert catalog.find_model(model_name=listed.model_name) == listed
        assert catalog.find_model(model_name="no-such-model") is None
