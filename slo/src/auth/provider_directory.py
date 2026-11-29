"""Display names for the providers a person can sign in to, in the order both clients list them."""

from __future__ import annotations

from src.auth.credential_dao import ProviderName

__all__ = ["PROVIDER_DISPLAY_NAMES"]

PROVIDER_DISPLAY_NAMES: tuple[tuple[ProviderName, str], ...] = (
    (ProviderName.ANTHROPIC, "Anthropic (Claude / Claude Code)"),
    (ProviderName.OPENAI, "OpenAI (ChatGPT)"),
    (ProviderName.KIMI_FOR_CODING, "Kimi For Coding"),
    (ProviderName.OPENROUTER, "OpenRouter"),
)
"""Provider and its label, in list order. The TUI provider picker and the desktop provider list both read it."""
