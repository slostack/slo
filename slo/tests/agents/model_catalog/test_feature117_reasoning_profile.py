"""117.c.1 path-aware ``chatgpt_codex_off_effort`` DAO, entry-guard and cache contracts."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import cast

import pytest
from pydantic import ValidationError

from src.agents.model_catalog.dao import (
    ModelCatalogCacheDAO,
    ModelCatalogEntryDAO,
    ModelReasoningProfileDAO,
    ProviderCatalogCacheDAO,
)
from src.agents.model_catalog.seed import SeedModelCatalog
from src.agents.model_catalog.service import ModelCatalogService
from src.agents.model_catalog.store import ModelCatalogStore
from src.auth.credential_dao import ProviderName

_TERRA_PROFILE_DUMP: dict[str, object] = {
    "supported_levels": ("off", "minimal", "low", "medium", "high", "xhigh", "max"),
    "default_level": "medium",
    "provider_effort_map": {
        "off": "none",
        "minimal": "low",
        "low": "low",
        "medium": "medium",
        "high": "high",
        "xhigh": "xhigh",
        "max": "max",
    },
    "provider_budget_map": {},
    "provider_reasoning_required": False,
    "forbid_sampling_parameters_when_enabled": True,
}


@pytest.mark.parametrize("value", ["low", None, "medium"])
def test_chatgpt_codex_off_effort_valid_values_construct(value: str | None) -> None:
    """Valid values construct, and ``model_copy`` keeps them."""
    profile = ModelReasoningProfileDAO.model_validate(
        {**_TERRA_PROFILE_DUMP, "chatgpt_codex_off_effort": value}
    )
    assert profile.chatgpt_codex_off_effort == value
    assert profile.model_copy().chatgpt_codex_off_effort == value


@pytest.mark.parametrize(
    "mutation,message",
    [
        ("no_off_level", "chatgpt_codex_off_effort requires 'off' in supported_levels."),
        ("required", "chatgpt_codex_off_effort is redundant when provider_reasoning_required=True."),
        ("empty", "chatgpt_codex_off_effort must name an enabled provider effort, not 'none'."),
        ("spaces", "chatgpt_codex_off_effort must name an enabled provider effort, not 'none'."),
        ("none", "chatgpt_codex_off_effort must name an enabled provider effort, not 'none'."),
        ("None", "chatgpt_codex_off_effort must name an enabled provider effort, not 'none'."),
        ("LOW", "chatgpt_codex_off_effort must be a mapped enabled OpenAI effort."),
        ("padded", "chatgpt_codex_off_effort must be a mapped enabled OpenAI effort."),
        ("ultra", "chatgpt_codex_off_effort must be a mapped enabled OpenAI effort."),
        ("bogus", "chatgpt_codex_off_effort must be a mapped enabled OpenAI effort."),
        ("unmapped", "chatgpt_codex_off_effort must be a mapped enabled OpenAI effort."),
    ],
)
def test_chatgpt_codex_off_effort_validation(mutation: str, message: str) -> None:
    """Each invalid case raises the exact §4.1 message through ValidationError."""
    data: dict[str, object] = {**_TERRA_PROFILE_DUMP, "chatgpt_codex_off_effort": "low"}
    effort_map: dict[str, str] = cast(dict[str, str], _TERRA_PROFILE_DUMP["provider_effort_map"])
    if mutation == "no_off_level":
        data["supported_levels"] = ("minimal", "low", "medium", "high", "xhigh", "max")
        data["provider_effort_map"] = {key: effort for key, effort in effort_map.items() if key != "off"}
    elif mutation == "required":
        data["provider_reasoning_required"] = True
    elif mutation in {"empty", "spaces", "none", "None", "LOW", "padded", "ultra", "bogus"}:
        data["chatgpt_codex_off_effort"] = {
            "empty": "",
            "spaces": "  ",
            "none": "none",
            "None": "None",
            "LOW": "LOW",
            "padded": " low ",
            "ultra": "ultra",
            "bogus": "bogus",
        }[mutation]
    elif mutation == "unmapped":
        data["chatgpt_codex_off_effort"] = "xhigh"
        data["provider_effort_map"] = {
            **effort_map,
            "xhigh": "max",
        }
    with pytest.raises(ValidationError, match=re.escape(message)):
        ModelReasoningProfileDAO.model_validate(data)


@pytest.mark.parametrize(
    "mutation",
    ["requires_responses_api_false", "supports_chatgpt_codex_false", "openrouter_provider"],
)
def test_codex_off_effort_requires_protected_codex_record(mutation: str) -> None:
    """The entry guard rejects a lane-dependent profile on unprotected records."""
    data = SeedModelCatalog.load().entries["gpt-6-luna"].model_dump()
    data["reasoning_profile"]["chatgpt_codex_off_effort"] = "low"
    if mutation == "requires_responses_api_false":
        data["requires_responses_api"] = False
    elif mutation == "supports_chatgpt_codex_false":
        data["supports_chatgpt_codex"] = False
    elif mutation == "openrouter_provider":
        data["provider"] = ProviderName.OPENROUTER
    with pytest.raises(
        ValidationError,
        match=re.escape(
            "chatgpt_codex_off_effort requires an OpenAI record with "
            "supports_chatgpt_codex and requires_responses_api."
        ),
    ):
        ModelCatalogEntryDAO.model_validate(data)


def test_codex_off_effort_entry_guard_accepts_terra_and_plain_records() -> None:
    """Terra constructs and keeps ``low`` through ``model_copy``; a None field is free."""
    terra = SeedModelCatalog.load().entries["gpt-6.1-terra"]
    assert terra.reasoning_profile.chatgpt_codex_off_effort == "low"
    assert terra.model_copy().reasoning_profile.chatgpt_codex_off_effort == "low"
    plain = SeedModelCatalog.load().entries["gpt-5.4"]
    assert plain.reasoning_profile.chatgpt_codex_off_effort is None


def test_chatgpt_codex_off_effort_is_excluded_only_at_disk_boundary(isolated_slo_home: Path) -> None:
    """The key never reaches the cache file, yet the seed value survives the merge (A9)."""
    from src.agents.model_catalog.dao import ModelCatalogCacheDAO, ProviderCatalogCacheDAO

    terra = SeedModelCatalog.load().entries["gpt-6.1-terra"]
    assert terra.reasoning_profile.chatgpt_codex_off_effort == "low"
    cache = ModelCatalogCacheDAO(
        provider_slices=[
            ProviderCatalogCacheDAO(provider=provider, entries=[terra]) for provider in ProviderName
        ]
    )
    path = isolated_slo_home / "global" / "model_catalog_cache.v2.json"
    assert path.resolve().is_relative_to(isolated_slo_home.resolve())
    assert ModelCatalogStore.write_provider_cache(cache=cache).committed
    raw = json.loads(path.read_text(encoding="utf-8"))
    for provider_slice in raw["provider_slices"]:
        entry = provider_slice["entries"][0]
        assert "chatgpt_codex_off_effort" not in entry["reasoning_profile"]
        assert "supports_chatgpt_codex" not in entry
        assert "requires_responses_api" not in entry
        assert entry["reasoning_profile"]["provider_effort_map"]["off"] == "none"
    loaded = ModelCatalogStore.load_provider_cache()
    assert loaded is not None
    loaded_entry = loaded.provider_slices[0].entries[0]
    assert loaded_entry.reasoning_profile.chatgpt_codex_off_effort is None
    merged = ModelCatalogService._merge_entry(seed_entry=terra, cached_entry=loaded_entry)
    assert merged.reasoning_profile.chatgpt_codex_off_effort == "low"
