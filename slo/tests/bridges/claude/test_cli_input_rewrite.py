"""Behavior of the Claude CLI tool-input escape rewrite model."""

import copy
from typing import Any

from src.bridges.claude.sdk.cli_input_rewrite import ClaudeCliInputRewrite

BACKSLASH = chr(92)
NBSP = chr(0x00A0)
SECTION = chr(0x00A7)


def token(*, hex_digits: str) -> str:
    """Build a literal escape token at runtime so no source line contains one."""
    return f"{BACKSLASH}u{hex_digits}"


def rewrite(*, value: Any) -> Any:
    """Apply the rewrite to one value wrapped in a single-field arguments object."""
    return ClaudeCliInputRewrite.apply(arguments={"field": value})["field"]


def test_single_token_becomes_character() -> None:
    assert rewrite(value=f"a{token(hex_digits='00a0')}b") == f"a{NBSP}b"


def test_several_tokens_all_become_characters() -> None:
    text = f"{token(hex_digits='00a0')}x{token(hex_digits='00a7')}"
    assert rewrite(value=text) == f"{NBSP}x{SECTION}"


def test_hex_is_case_insensitive() -> None:
    assert rewrite(value=token(hex_digits="00A7")) == SECTION
    assert rewrite(value=token(hex_digits="00a7")) == SECTION


def test_nested_objects_and_arrays_are_rewritten() -> None:
    arguments = {"a": {"b": [token(hex_digits="00a0"), {"c": token(hex_digits="00a7")}]}}
    assert ClaudeCliInputRewrite.apply(arguments=arguments) == {"a": {"b": [NBSP, {"c": SECTION}]}}


def test_escaped_backslash_leaves_text_unchanged() -> None:
    text = f"{BACKSLASH}{token(hex_digits='00a7')}"
    assert rewrite(value=text) == text


def test_mixed_escaped_and_normal_token_in_one_string() -> None:
    escaped = f"{BACKSLASH}{token(hex_digits='00a7')}"
    text = f"{escaped} {token(hex_digits='00a0')}"
    assert rewrite(value=text) == f"{escaped} {NBSP}"


def test_three_backslashes_decode_after_the_escaped_pair() -> None:
    text = f"{BACKSLASH * 2}{token(hex_digits='00a7')}"
    assert rewrite(value=text) == f"{BACKSLASH * 2}{SECTION}"


def test_surrogate_stays_unchanged() -> None:
    for digits in ("d800", "DFFF"):
        assert rewrite(value=token(hex_digits=digits)) == token(hex_digits=digits)


def test_keys_numbers_and_booleans_are_unchanged() -> None:
    key = token(hex_digits="00a7")
    arguments = {key: 1, "flag": True, "none": None, "n": 2.5}
    assert ClaudeCliInputRewrite.apply(arguments=arguments) == arguments
    result = ClaudeCliInputRewrite.apply(arguments=arguments)
    assert result["flag"] is True
    assert type(result[key]) is int


def test_input_is_not_mutated() -> None:
    arguments = {"a": [token(hex_digits="00a0")], "b": {"c": token(hex_digits="00a7")}}
    snapshot = copy.deepcopy(arguments)
    result = ClaudeCliInputRewrite.apply(arguments=arguments)
    assert arguments == snapshot
    assert result is not arguments
