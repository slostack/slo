"""Tests for the model catalog seed data."""

from __future__ import annotations

import pytest

from src.agents.model_catalog.dao import (
    ModelCatalogEntryDAO,
    ModelCatalogSnapshotDAO,
    ModelReasoningProfileDAO,
    ModelRuntimeProfileDAO,
    ReasoningLevel,
)
from src.agents.model_catalog.seed import SeedModelCatalog
from src.auth.credential_dao import ProviderName


@pytest.mark.parametrize(
    "model_name,label,required,codex_off_effort",
    [
        ("gpt-6-luna", "GPT-6 Luna", False, None),
        ("gpt-6.1-sol", "GPT-6.1 Sol", True, None),
        ("gpt-6-sol", "GPT-6 Sol", False, None),
        ("gpt-6.2-astra", "GPT-6.2 Astra", True, None),
        ("gpt-6.2-sol", "GPT-6.2 Sol", True, None),
        ("gpt-6.1-terra", "GPT-6.1 Terra", False, "low"),
    ],
)
def test_gpt6_exact_seed_contract(
    model_name: str, label: str, required: bool, codex_off_effort: str | None
) -> None:
    """Three distinct dual-lane OpenAI entries carry exact local policy."""
    snapshot = SeedModelCatalog.load()
    entry = snapshot.entries[model_name]
    assert entry.display_name == label
    assert entry.provider is ProviderName.OPENAI
    assert entry.support_tier == "first_class"
    assert entry.visible_in_picker is True
    assert entry.aliases == ()
    assert entry.api_model_name is None
    assert entry.availability == "available"
    assert entry.capabilities is None
    assert entry.supports_chatgpt_codex is True
    assert entry.requires_responses_api is True
    assert entry.runtime_profile.model_dump() == {
        "max_tokens": 128000,
        "context_window": 1050000,
        "streaming": True,
        "requests_per_minute": 500,
        "tokens_per_minute": 500000,
        "automatic_retry_attempts": 2,
        "local_retry_wait_cap_seconds": 30,
    }
    assert entry.reasoning_profile.model_dump() == {
        "supported_levels": ("off", "minimal", "low", "medium", "high", "xhigh", "max"),
        "default_level": "medium",
        "provider_effort_map": {
            "off": "low" if required else "none",
            "minimal": "low",
            "low": "low",
            "medium": "medium",
            "high": "high",
            "xhigh": "xhigh",
            "max": "max",
        },
        "provider_budget_map": {},
        "provider_reasoning_required": required,
        "forbid_sampling_parameters_when_enabled": True,
        "chatgpt_codex_off_effort": codex_off_effort,
    }
    assert "openrouter:typesafe/jev-router" not in snapshot.entries
    assert snapshot.entries["gpt-6-astra"].supports_chatgpt_codex is True
    assert snapshot.entries["gpt-6-astra"].requires_responses_api is False


class TestSeedCatalog:
    """First-class entries and snapshot invariants."""

    def test_seed_loads_first_class_entries(self) -> None:
        """All eight spec-55 models are present as first-class entries."""
        snapshot = SeedModelCatalog.load()

        for model_name in [
            "gpt-5.5",
            "gpt-5.6-luna",
            "gpt-5.6-sol",
            "gpt-5.6-terra",
            "claude-fable",
            "claude-mythos",
            "kimi-k3",
            "kimi-for-coding-highspeed",
        ]:
            assert model_name in snapshot.entries, model_name
            assert snapshot.entries[model_name].support_tier == "first_class"

    def test_claude_mythos_is_hidden_by_default(self) -> None:
        """The conditional first-class entry is not visible until discovery."""
        snapshot = SeedModelCatalog.load()

        entry = snapshot.entries["claude-mythos"]
        assert entry.visible_in_picker is False

    def test_claude_mythos_reasoning_capped_at_high(self) -> None:
        """Seed data does not claim xhigh for claude-mythos."""
        snapshot = SeedModelCatalog.load()

        entry = snapshot.entries["claude-mythos"]
        assert "xhigh" not in entry.reasoning_profile.supported_levels
        assert "high" in entry.reasoning_profile.supported_levels

    def test_openai_flagship_reasoning_supports_xhigh(self) -> None:
        """GPT-5.5/5.6 seeded with xhigh reasoning support."""
        snapshot = SeedModelCatalog.load()

        for model_name in ["gpt-5.5", "gpt-5.6-luna", "gpt-5.6-sol", "gpt-5.6-terra"]:
            assert "xhigh" in snapshot.entries[model_name].reasoning_profile.supported_levels

    def test_kimi_k3_profile_has_only_verified_effort_levels(self) -> None:
        """K3 declares its verified levels, default, and native effort map."""
        snapshot = SeedModelCatalog.load()

        profile = snapshot.entries["kimi-k3"].reasoning_profile
        assert list(profile.supported_levels) == ["low", "high", "xhigh"]
        assert profile.default_level == "xhigh"
        assert profile.provider_effort_map == {
            "low": "low",
            "high": "high",
            "xhigh": "max",
        }

    def test_kimi_k3_runtime_profile_changes_only_context_window(self) -> None:
        """K3's runtime profile is the family shape with only the window raised (117.a.1 A3)."""
        snapshot = SeedModelCatalog.load()

        assert snapshot.entries["kimi-k3"].runtime_profile.model_dump() == {
            "max_tokens": 32_768,
            "context_window": 1_048_576,
            "streaming": True,
            "requests_per_minute": 20,
            "tokens_per_minute": 200_000,
            "automatic_retry_attempts": 3,
            "local_retry_wait_cap_seconds": 30,
        }

    def test_kimi_template_keeps_family_runtime_profile(self) -> None:
        """The ``kimi-`` discovery template keeps the shared 262,144 family window (117.a.1 A3)."""
        snapshot = SeedModelCatalog.load()

        template = next(t for t in snapshot.templates if "kimi-" in t.family_patterns)
        assert template.runtime_profile.context_window == 262_144
        assert template.runtime_profile.requests_per_minute == 20

    @pytest.mark.parametrize("model_name", ["kimi-for-coding", "kimi-for-coding-highspeed"])
    def test_k2_models_remain_off_only(self, model_name: str) -> None:
        """K2 coding models do not expose configurable reasoning in seed."""
        snapshot = SeedModelCatalog.load()

        profile = snapshot.entries[model_name].reasoning_profile
        assert list(profile.supported_levels) == ["off"]
        assert profile.default_level == "off"
        assert profile.provider_effort_map == {}

    def test_existing_models_preserved(self) -> None:
        """Pre-spec-55 curated models remain first-class."""
        snapshot = SeedModelCatalog.load()

        for model_name in [
            "claude-opus-4-7",
            "claude-sonnet-4-6",
            "gpt-5.4",
            "gpt-5-codex",
            "kimi-for-coding",
        ]:
            assert model_name in snapshot.entries

    def test_provider_assignment(self) -> None:
        """New models map to the correct providers."""
        snapshot = SeedModelCatalog.load()

        assert snapshot.entries["gpt-5.5"].provider is ProviderName.OPENAI
        assert snapshot.entries["claude-fable"].provider is ProviderName.ANTHROPIC
        assert snapshot.entries["kimi-k3"].provider is ProviderName.KIMI_FOR_CODING


class TestSeedTemplates:
    """Family templates for future discovery."""

    def test_openai_latest_template_is_visible(self) -> None:
        """The GPT-5.5/5.6 family template defaults to visible."""
        snapshot = SeedModelCatalog.load()

        template = next(t for t in snapshot.templates if "gpt-5." in t.family_patterns)
        assert template.default_visible is True
        assert template.provider is ProviderName.OPENAI

    def test_anthropic_latest_template_is_visible(self) -> None:
        """The Claude family template defaults to visible."""
        snapshot = SeedModelCatalog.load()

        template = next(t for t in snapshot.templates if "claude-" in t.family_patterns)
        assert template.default_visible is True
        assert template.provider is ProviderName.ANTHROPIC

    def test_kimi_latest_template_is_visible(self) -> None:
        """The Kimi family template defaults to visible."""
        snapshot = SeedModelCatalog.load()

        template = next(t for t in snapshot.templates if "kimi-" in t.family_patterns)
        assert template.default_visible is True
        assert template.provider is ProviderName.KIMI_FOR_CODING


class TestSeedAliases:
    """Backward-compatible aliases are explicit."""

    def test_legacy_moonshot_aliases_resolve(self) -> None:
        """Legacy moonshot aliases resolve to kimi-for-coding."""
        snapshot = SeedModelCatalog.load()

        for alias in ["moonshot-k2", "moonshot-for-coding"]:
            assert alias in snapshot.aliases
            assert snapshot.aliases[alias].canonical_model_name == "kimi-for-coding"

    def test_kimi_k2_alias_is_compatibility_only(self) -> None:
        """The kimi-k2 alias is marked compatibility_only."""
        snapshot = SeedModelCatalog.load()

        assert snapshot.aliases["kimi-k2"].support_tier == "compatibility_only"


class TestClaude48SeedEntries:
    """Spec-54 first-class Claude 4.8 / Haiku 4.5 / 1M-context entries."""

    NEW_MODEL_NAMES: list[str] = [
        "claude-opus-4-8",
        "claude-opus-4-8-1m-context",
        "claude-sonnet-4-6-1m-context",
        "claude-haiku-4-5",
    ]

    def test_new_models_are_first_class_visible_anthropic_entries(self) -> None:
        """All four spec-54 models are first-class, picker-visible Anthropic entries."""
        snapshot = SeedModelCatalog.load()

        for model_name in self.NEW_MODEL_NAMES:
            entry = snapshot.entries[model_name]
            assert entry.support_tier == "first_class", model_name
            assert entry.visible_in_picker is True, model_name
            assert entry.provider is ProviderName.ANTHROPIC, model_name

    def test_new_models_display_names(self) -> None:
        """Each spec-54 entry carries its spec'd display name."""
        snapshot = SeedModelCatalog.load()

        assert snapshot.entries["claude-opus-4-8"].display_name == "Claude Opus 4.8"
        assert snapshot.entries["claude-opus-4-8-1m-context"].display_name == "Claude Opus 4.8 (1M context)"
        assert (
            snapshot.entries["claude-sonnet-4-6-1m-context"].display_name == "Claude Sonnet 4.6 (1M context)"
        )
        assert snapshot.entries["claude-haiku-4-5"].display_name == "Claude Haiku 4.5"

    def test_context_windows(self) -> None:
        """1M variants expose the 1M context window; base models stay at 200K."""
        snapshot = SeedModelCatalog.load()

        assert snapshot.entries["claude-opus-4-8-1m-context"].runtime_profile.context_window == 1_000_000
        assert snapshot.entries["claude-opus-4-8"].runtime_profile.context_window == 200_000
        assert snapshot.entries["claude-sonnet-4-6-1m-context"].runtime_profile.context_window == 1_000_000

    def test_max_tokens(self) -> None:
        """Opus variants carry the 128K ceiling; sonnet-1M and haiku carry 64K."""
        snapshot = SeedModelCatalog.load()

        assert snapshot.entries["claude-opus-4-8"].runtime_profile.max_tokens == 128_000
        assert snapshot.entries["claude-opus-4-8-1m-context"].runtime_profile.max_tokens == 128_000
        assert snapshot.entries["claude-sonnet-4-6-1m-context"].runtime_profile.max_tokens == 64_000
        assert snapshot.entries["claude-haiku-4-5"].runtime_profile.max_tokens == 64_000

    def test_xhigh_support_only_on_opus_variants(self) -> None:
        """Opus 4.8 variants support xhigh; sonnet-1M and haiku do not."""
        snapshot = SeedModelCatalog.load()

        assert "xhigh" in snapshot.entries["claude-opus-4-8"].reasoning_profile.supported_levels
        assert "xhigh" in snapshot.entries["claude-opus-4-8-1m-context"].reasoning_profile.supported_levels
        assert (
            "xhigh" not in snapshot.entries["claude-sonnet-4-6-1m-context"].reasoning_profile.supported_levels
        )
        assert "xhigh" not in snapshot.entries["claude-haiku-4-5"].reasoning_profile.supported_levels

    def test_rate_limit_knobs_mirror_existing_anthropic_entries(self) -> None:
        """RPM/TPM/retry knobs match the existing Anthropic entries."""
        snapshot = SeedModelCatalog.load()

        for model_name in self.NEW_MODEL_NAMES:
            profile = snapshot.entries[model_name].runtime_profile
            assert profile.requests_per_minute == 60, model_name
            assert profile.tokens_per_minute == 200_000, model_name
            assert profile.automatic_retry_attempts == 2, model_name
            assert profile.local_retry_wait_cap_seconds == 30, model_name
            assert profile.streaming is True, model_name


class TestApiModelNameSeedMappings:
    """Spec-54 api_model_name seed mappings (canonical name vs API model ID)."""

    def test_opus_1m_shares_api_id_with_base_opus(self) -> None:
        """claude-opus-4-8-1m-context routes to the claude-opus-4-8 API ID."""
        snapshot = SeedModelCatalog.load()

        assert snapshot.entries["claude-opus-4-8-1m-context"].api_model_name == "claude-opus-4-8"

    def test_sonnet_1m_shares_api_id_with_base_sonnet(self) -> None:
        """claude-sonnet-4-6-1m-context routes to the claude-sonnet-4-6 API ID."""
        snapshot = SeedModelCatalog.load()

        assert snapshot.entries["claude-sonnet-4-6-1m-context"].api_model_name == "claude-sonnet-4-6"

    def test_haiku_maps_to_dated_api_id(self) -> None:
        """claude-haiku-4-5 routes to the dated claude-haiku-4-5-20251001 API ID."""
        snapshot = SeedModelCatalog.load()

        assert snapshot.entries["claude-haiku-4-5"].api_model_name == "claude-haiku-4-5-20251001"

    def test_opus_4_8_api_model_name_is_identity(self) -> None:
        """claude-opus-4-8 has no api_model_name override (identity)."""
        snapshot = SeedModelCatalog.load()

        assert snapshot.entries["claude-opus-4-8"].api_model_name is None

    def test_fable_api_model_name_is_claude_fable_5(self) -> None:
        """claude-fable routes to the claude-fable-5 API ID; the name is unchanged."""
        snapshot = SeedModelCatalog.load()

        entry = snapshot.entries["claude-fable"]
        assert entry.model_name == "claude-fable"
        assert entry.api_model_name == "claude-fable-5"


class TestAnthropicProviderDefault:
    """Spec-54 Anthropic provider default model."""

    def test_anthropic_default_is_opus_4_8_1m_context(self) -> None:
        """provider_default_models lands Anthropic on claude-opus-4-8-1m-context."""
        defaults = SeedModelCatalog.provider_default_models()

        assert defaults[ProviderName.ANTHROPIC] == "claude-opus-4-8-1m-context"


class TestAstraSeedEntry:
    """Feature 83.a.1: first-class, picker-visible ``gpt-6-astra`` catalog record."""

    def test_astra_seed_entry_has_evidence_backed_runtime_policy(self) -> None:
        """Astra's identity, visibility, and runtime policy match the spec table."""
        snapshot = SeedModelCatalog.load()

        assert "gpt-6-astra" in snapshot.entries
        entry = snapshot.entries["gpt-6-astra"]
        assert entry.model_name == "gpt-6-astra"
        assert entry.api_model_name is None
        assert entry.provider is ProviderName.OPENAI
        assert entry.support_tier == "first_class"
        assert entry.visible_in_picker is True
        runtime = entry.runtime_profile
        assert runtime.context_window == 1_050_000
        assert runtime.max_tokens == 128_000
        assert runtime.streaming is True
        assert runtime.requests_per_minute == 500
        assert runtime.tokens_per_minute == 500_000
        assert runtime.automatic_retry_attempts == 2
        assert runtime.local_retry_wait_cap_seconds == 30

    def test_astra_is_the_only_astra_entry(self) -> None:
        """Exactly one seed entry carries the Astra identity or API ID."""
        snapshot = SeedModelCatalog.load()

        astral_entries = [
            entry
            for entry in snapshot.entries.values()
            if entry.model_name == "gpt-6-astra" or entry.api_model_name == "gpt-6-astra"
        ]
        assert len(astral_entries) == 1
        assert "astra" not in snapshot.aliases

    def test_astra_seed_profile_maps_all_canonical_levels(self) -> None:
        """Astra supports all seven levels, defaults high, and maps efforts exactly."""
        snapshot = SeedModelCatalog.load()

        profile = snapshot.entries["gpt-6-astra"].reasoning_profile
        assert list(profile.supported_levels) == [
            "off",
            "minimal",
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
        ]
        assert profile.default_level == "high"
        assert profile.provider_effort_map == {
            "off": "low",
            "minimal": "low",
            "low": "low",
            "medium": "medium",
            "high": "high",
            "xhigh": "xhigh",
            "max": "max",
        }
        assert profile.provider_budget_map == {}
        assert profile.provider_reasoning_required is True
        assert profile.forbid_sampling_parameters_when_enabled is True

    def test_legacy_k3_profile_remains_unchanged(self) -> None:
        """K3 keeps low/high/xhigh with the existing ``xhigh -> max`` mapping."""
        snapshot = SeedModelCatalog.load()

        profile = snapshot.entries["kimi-k3"].reasoning_profile
        assert list(profile.supported_levels) == ["low", "high", "xhigh"]
        assert profile.default_level == "xhigh"
        assert profile.provider_effort_map == {
            "low": "low",
            "high": "high",
            "xhigh": "max",
        }
        assert profile.provider_reasoning_required is False
        assert profile.forbid_sampling_parameters_when_enabled is False

    def test_legacy_profiles_default_both_astra_flags_to_false(self) -> None:
        """No legacy profile gains the new reasoning-policy flags."""
        snapshot = SeedModelCatalog.load()

        for model_name, entry in snapshot.entries.items():
            if model_name in {
                "gpt-6-astra",
                "gpt-6-luna",
                "gpt-6.1-sol",
                "gpt-6-sol",
                "gpt-6.2-astra",
                "gpt-6.2-sol",
                "gpt-6.1-terra",
                "gpt-6.3-astra",
                "gpt-5.6-cyber",
            }:
                continue
            assert entry.reasoning_profile.provider_reasoning_required is False, model_name
            assert entry.reasoning_profile.forbid_sampling_parameters_when_enabled is False, model_name
            assert entry.reasoning_profile.chatgpt_codex_off_effort is None, model_name

    def test_openai_provider_default_remains_gpt_5_4(self) -> None:
        """Adding Astra does not promote it to the OpenAI provider default."""
        defaults = SeedModelCatalog.provider_default_models()

        assert defaults[ProviderName.OPENAI] == "gpt-5.4"

    def test_openai_discovery_template_retains_flagship_profile(self) -> None:
        """The gpt-5.* family template keeps the six-level flagship profile."""
        snapshot = SeedModelCatalog.load()

        template = next(t for t in snapshot.templates if "gpt-5." in t.family_patterns)
        assert "max" not in template.reasoning_profile.supported_levels
        assert template.reasoning_profile.provider_reasoning_required is False


class TestSpec122AdmittedSeedEntries:
    """Spec 122 admitted catalog records; expected values come from the contract."""

    EXPECTED_ANTHROPIC_RUNTIME: dict[str, object] = {
        "max_tokens": 128_000,
        "context_window": 1_000_000,
        "streaming": True,
        "requests_per_minute": 60,
        "tokens_per_minute": 200_000,
        "automatic_retry_attempts": 2,
        "local_retry_wait_cap_seconds": 30,
    }
    EXPECTED_KIMI_RUNTIME: dict[str, object] = {
        "max_tokens": 32_768,
        "context_window": 1_048_576,
        "streaming": True,
        "requests_per_minute": 20,
        "tokens_per_minute": 200_000,
        "automatic_retry_attempts": 3,
        "local_retry_wait_cap_seconds": 30,
    }
    EXPECTED_OPENAI_REASONING: dict[str, object] = {
        "supported_levels": ("off", "minimal", "low", "medium", "high", "xhigh", "max"),
        "default_level": "medium",
        "provider_effort_map": {
            "off": "low",
            "minimal": "low",
            "low": "low",
            "medium": "medium",
            "high": "high",
            "xhigh": "xhigh",
            "max": "max",
        },
        "provider_budget_map": {},
        "provider_reasoning_required": True,
        "forbid_sampling_parameters_when_enabled": True,
        "chatgpt_codex_off_effort": None,
    }
    """Mirrors the seed's ``_gpt6_reasoning_profile(provider_reasoning_required=True)`` output."""

    def expected_anthropic_reasoning_dump(self, *, supports_xhigh: bool) -> dict[str, object]:
        """Build the expected adaptive Anthropic reasoning profile from the contract.

        Args:
            supports_xhigh: Whether the entry supports Slo's xhigh tier.

        Returns:
            dict[str, object]: The exact ``model_dump`` of the admitted profile.
        """
        supported_levels: list[str] = ["off", "minimal", "low", "medium", "high"]
        provider_effort_map: dict[str, str] = {
            "minimal": "low",
            "low": "low",
            "medium": "medium",
            "high": "high",
        }
        if supports_xhigh:
            supported_levels.append("xhigh")
            provider_effort_map["xhigh"] = "high"
        return {
            "supported_levels": tuple(supported_levels),
            "default_level": "high",
            "provider_effort_map": provider_effort_map,
            "provider_budget_map": {},
            "provider_reasoning_required": False,
            "forbid_sampling_parameters_when_enabled": False,
            "chatgpt_codex_off_effort": None,
        }

    @pytest.mark.parametrize(
        "model_name,display_name,supports_xhigh",
        [
            ("claude-opus-5-6", "Claude Opus 5.6", True),
            ("claude-sonnet-5-6", "Claude Sonnet 5.6", False),
            ("claude-fable-5-2", "Claude Fable 5.2", False),
            ("claude-fable-5-1", "Claude Fable 5.1", False),
            ("claude-mythos-5-1", "Claude Mythos 5.1", False),
            ("claude-mythos-5-2", "Claude Mythos 5.2", False),
            ("claude-opus-5", "Claude Opus 5", True),
            ("claude-sonnet-5", "Claude Sonnet 5", False),
        ],
    )
    def test_admitted_anthropic_entries_match_the_contract(
        self, model_name: str, display_name: str, supports_xhigh: bool
    ) -> None:
        """Each admitted Anthropic record carries the exact contract identity and profiles."""
        snapshot = SeedModelCatalog.load()

        entry = snapshot.entries[model_name]
        assert entry.provider is ProviderName.ANTHROPIC
        assert entry.display_name == display_name
        assert entry.support_tier == "first_class"
        assert entry.visible_in_picker is True
        assert entry.aliases == ()
        assert entry.api_model_name is None
        assert entry.availability == "available"
        assert entry.capabilities is None
        assert entry.supports_chatgpt_codex is True
        assert entry.requires_responses_api is False
        assert entry.runtime_profile.model_dump() == self.EXPECTED_ANTHROPIC_RUNTIME
        assert entry.reasoning_profile.model_dump() == self.expected_anthropic_reasoning_dump(
            supports_xhigh=supports_xhigh
        )

    @pytest.mark.parametrize(
        "model_name,display_name,context_window,supports_chatgpt_codex",
        [
            ("gpt-6.3-astra", "GPT-6.3 Astra", 922_000, True),
            ("gpt-5.6-cyber", "GPT-5.6 Cyber", 272_000, False),
        ],
    )
    def test_admitted_openai_entries_match_the_contract(
        self,
        model_name: str,
        display_name: str,
        context_window: int,
        supports_chatgpt_codex: bool,
    ) -> None:
        """Each admitted OpenAI record mirrors gpt-6.2-astra except its window and Codex flag."""
        snapshot = SeedModelCatalog.load()

        entry = snapshot.entries[model_name]
        assert entry.provider is ProviderName.OPENAI
        assert entry.display_name == display_name
        assert entry.support_tier == "first_class"
        assert entry.visible_in_picker is True
        assert entry.aliases == ()
        assert entry.api_model_name is None
        assert entry.availability == "available"
        assert entry.capabilities is None
        assert entry.supports_chatgpt_codex is supports_chatgpt_codex
        assert entry.requires_responses_api is True
        assert entry.runtime_profile.model_dump() == {
            "max_tokens": 128_000,
            "context_window": context_window,
            "streaming": True,
            "requests_per_minute": 500,
            "tokens_per_minute": 500_000,
            "automatic_retry_attempts": 2,
            "local_retry_wait_cap_seconds": 30,
        }
        assert entry.reasoning_profile.model_dump() == self.EXPECTED_OPENAI_REASONING

    @pytest.mark.parametrize(
        "model_name,display_name,api_model_name,max_tokens",
        [
            ("k3.2-flash", "Kimi K3.2 Flash", None, 32_768),
            ("kimi-k3.1-pro", "Kimi K3.1 Pro", "k3.1-pro", 131_072),
            ("kimi-k3.1-pro-highspeed", "Kimi K3.1 Pro Highspeed", "k3.1-pro-highspeed", 131_072),
        ],
    )
    def test_admitted_kimi_entries_match_the_contract(
        self, model_name: str, display_name: str, api_model_name: str | None, max_tokens: int
    ) -> None:
        """Each admitted Kimi record carries the K3 reasoning profile, its wire ID and max output."""
        snapshot = SeedModelCatalog.load()

        entry = snapshot.entries[model_name]
        assert entry.provider is ProviderName.KIMI_FOR_CODING
        assert entry.display_name == display_name
        assert entry.support_tier == "first_class"
        assert entry.visible_in_picker is True
        assert entry.aliases == ()
        assert entry.api_model_name == api_model_name
        assert entry.availability == "available"
        assert entry.capabilities is None
        assert entry.supports_chatgpt_codex is True
        assert entry.requires_responses_api is False
        assert entry.runtime_profile.model_dump() == {**self.EXPECTED_KIMI_RUNTIME, "max_tokens": max_tokens}
        assert entry.reasoning_profile.model_dump() == {
            "supported_levels": ("low", "high", "xhigh"),
            "default_level": "xhigh",
            "provider_effort_map": {"low": "low", "high": "high", "xhigh": "max"},
            "provider_budget_map": {},
            "provider_reasoning_required": False,
            "forbid_sampling_parameters_when_enabled": False,
            "chatgpt_codex_off_effort": None,
        }

    def test_claude_fable_window_correction_keeps_everything_else(self) -> None:
        """The claude-fable capacity correction changes only its context window."""
        snapshot = SeedModelCatalog.load()

        entry = snapshot.entries["claude-fable"]
        assert entry.provider is ProviderName.ANTHROPIC
        assert entry.display_name == "Claude Fable"
        assert entry.support_tier == "first_class"
        assert entry.visible_in_picker is True
        assert entry.aliases == ()
        assert entry.api_model_name == "claude-fable-5"
        assert entry.availability == "available"
        assert entry.capabilities is None
        assert entry.supports_chatgpt_codex is True
        assert entry.requires_responses_api is False
        assert entry.runtime_profile.model_dump() == {
            **self.EXPECTED_ANTHROPIC_RUNTIME,
            "max_tokens": 64_000,
        }
        assert entry.reasoning_profile.model_dump() == self.expected_anthropic_reasoning_dump(
            supports_xhigh=False
        )

    def test_blocked_and_duplicate_names_stay_out_of_the_catalog(self) -> None:
        """claude-fable-5 is never admitted, and no aliases appear."""
        snapshot = SeedModelCatalog.load()

        assert "claude-fable-5" not in snapshot.entries
        assert "claude-mythos-5-2" not in snapshot.aliases
        assert "claude-fable-5" not in snapshot.aliases
        assert "mythos-5-1" not in snapshot.aliases
        assert "mythos-5-2" not in snapshot.aliases
        assert "sonnet-5" not in snapshot.aliases
        assert "fable-5" not in snapshot.aliases

    def test_admitted_entries_keep_existing_validation_rules(self) -> None:
        """A snapshot containing only admitted-entry shapes stays valid end to end."""
        reasoning_k3 = ModelReasoningProfileDAO(
            supported_levels=("low", "high", "xhigh"),
            default_level="xhigh",
            provider_effort_map={"low": "low", "high": "high", "xhigh": "max"},
        )
        entries: list[ModelCatalogEntryDAO] = []
        for model_name, display_name, supports_xhigh in [
            ("claude-opus-5-6", "Claude Opus 5.6", True),
            ("claude-sonnet-5-6", "Claude Sonnet 5.6", False),
            ("claude-fable-5-2", "Claude Fable 5.2", False),
            ("claude-fable-5-1", "Claude Fable 5.1", False),
            ("claude-mythos-5-1", "Claude Mythos 5.1", False),
            ("claude-mythos-5-2", "Claude Mythos 5.2", False),
            ("claude-opus-5", "Claude Opus 5", True),
            ("claude-sonnet-5", "Claude Sonnet 5", False),
        ]:
            supported_levels: list[ReasoningLevel] = ["off", "minimal", "low", "medium", "high"]
            provider_effort_map: dict[ReasoningLevel, str] = {
                "minimal": "low",
                "low": "low",
                "medium": "medium",
                "high": "high",
            }
            if supports_xhigh:
                supported_levels.append("xhigh")
                provider_effort_map["xhigh"] = "high"
            entries.append(
                ModelCatalogEntryDAO(
                    model_name=model_name,
                    display_name=display_name,
                    provider=ProviderName.ANTHROPIC,
                    support_tier="first_class",
                    visible_in_picker=True,
                    aliases=(),
                    api_model_name=None,
                    runtime_profile=ModelRuntimeProfileDAO(
                        max_tokens=128_000,
                        context_window=1_000_000,
                        streaming=True,
                        requests_per_minute=60,
                        tokens_per_minute=200_000,
                        automatic_retry_attempts=2,
                        local_retry_wait_cap_seconds=30,
                    ),
                    reasoning_profile=ModelReasoningProfileDAO(
                        supported_levels=tuple(supported_levels),
                        default_level="high",
                        provider_effort_map=provider_effort_map,
                    ),
                )
            )
        for model_name, display_name, context_window, supports_chatgpt_codex in [
            ("gpt-6.3-astra", "GPT-6.3 Astra", 922_000, True),
            ("gpt-5.6-cyber", "GPT-5.6 Cyber", 272_000, False),
        ]:
            entries.append(
                ModelCatalogEntryDAO(
                    model_name=model_name,
                    display_name=display_name,
                    provider=ProviderName.OPENAI,
                    support_tier="first_class",
                    visible_in_picker=True,
                    aliases=(),
                    api_model_name=None,
                    supports_chatgpt_codex=supports_chatgpt_codex,
                    requires_responses_api=True,
                    runtime_profile=ModelRuntimeProfileDAO(
                        max_tokens=128_000,
                        context_window=context_window,
                        streaming=True,
                        requests_per_minute=500,
                        tokens_per_minute=500_000,
                        automatic_retry_attempts=2,
                        local_retry_wait_cap_seconds=30,
                    ),
                    reasoning_profile=ModelReasoningProfileDAO(
                        supported_levels=("off", "minimal", "low", "medium", "high", "xhigh", "max"),
                        default_level="medium",
                        provider_effort_map={
                            "off": "low",
                            "minimal": "low",
                            "low": "low",
                            "medium": "medium",
                            "high": "high",
                            "xhigh": "xhigh",
                            "max": "max",
                        },
                        provider_budget_map={},
                        provider_reasoning_required=True,
                        forbid_sampling_parameters_when_enabled=True,
                    ),
                )
            )
        for model_name, display_name, api_model_name in [
            ("k3.2-flash", "Kimi K3.2 Flash", None),
            ("kimi-k3.1-pro", "Kimi K3.1 Pro", "k3.1-pro"),
            ("kimi-k3.1-pro-highspeed", "Kimi K3.1 Pro Highspeed", "k3.1-pro-highspeed"),
        ]:
            entries.append(
                ModelCatalogEntryDAO(
                    model_name=model_name,
                    display_name=display_name,
                    provider=ProviderName.KIMI_FOR_CODING,
                    support_tier="first_class",
                    visible_in_picker=True,
                    aliases=(),
                    api_model_name=api_model_name,
                    runtime_profile=ModelRuntimeProfileDAO(
                        max_tokens=32_768,
                        context_window=1_048_576,
                        streaming=True,
                        requests_per_minute=20,
                        tokens_per_minute=200_000,
                        automatic_retry_attempts=3,
                        local_retry_wait_cap_seconds=30,
                    ),
                    reasoning_profile=reasoning_k3,
                )
            )

        snapshot = ModelCatalogSnapshotDAO(
            schema_version="1",
            generated_at="2026-12-22T00:00:00+00:00",
            entries={entry.model_name: entry for entry in entries},
            aliases={},
            templates=(),
        )
        assert set(snapshot.entries) == {entry.model_name for entry in entries}
