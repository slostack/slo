"""Lifetime-pinned ChatGPT/Codex OAuth request policy (117.c.1).

A LangChain chat model does not fix its request when it is built: it merges
constructor defaults, bound options and call-time kwargs on every call inside
``ChatOpenAI._get_request_payload``, and the openai SDK merges ``extra_body``
on top last. Filtering sampling only at construction is therefore not enough
on the OAuth lane — a bound or call-time ``temperature`` would still reach
``chatgpt.com/backend-api/codex/responses`` while reasoning is enabled.

``ChatGPTCodexChatOpenAI`` mirrors the Platform adapter's seam and order for
the Codex lane and adds the Codex-owned pins (``store=False``, the encrypted
reasoning include and the factory-owned ``prompt_cache_key``). The factory
uses it only for OAuth builds of ``requires_responses_api`` records; every
other OAuth build keeps the legacy ``SequencedChatOpenAI``.

Rollback: point ``LLMFactory._build_openai_lane`` back at
``build_chatgpt_backed_chat_openai`` for OAuth builds. ``gpt-6.1-terra`` must
then be removed too, because its OAuth sampling protection depends on this
adapter.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar, Optional

import httpx
from langchain_core.language_models import LanguageModelInput
from pydantic import PrivateAttr

from src.agents.providers.openai_codex import (
    chatgpt_backend_client_fields,
    openai_reasoning_payload,
)
from src.agents.providers.openai_platform import OpenAIRequestPolicy
from src.agents.providers.openai_responses_sequencing import SequencedChatOpenAI
from src.agents.reasoning_capabilities import ResolvedReasoningConfigDAO
from src.auth.credential_dao import AuthType, CredentialDAO

__all__ = [
    "ChatGPTCodexChatOpenAI",
    "ChatGPTCodexRequestPolicy",
    "build_protected_chatgpt_codex_chat_openai",
]


class ChatGPTCodexRequestPolicy(OpenAIRequestPolicy):
    """Codex-lane request policy: Platform sanitation plus backend-owned identity keys."""

    _PROTECTED_KEYS: ClassVar[frozenset[str]] = OpenAIRequestPolicy._PROTECTED_KEYS | {
        "store",
        "prompt_cache_key",
    }
    _EXTRA_PROTECTED_KEYS: ClassVar[frozenset[str]] = OpenAIRequestPolicy._EXTRA_PROTECTED_KEYS | {
        "include",
        "instructions",
    }
    _ENCRYPTED_REASONING_INCLUDE: ClassVar[str] = "reasoning.encrypted_content"

    @classmethod
    def drop_output_caps(cls, *, options: Mapping[str, object]) -> dict[str, object]:
        """Remove the three output-cap keys the Codex backend rejects.

        Matches the existing call-time rule in
        ``adapt_chatgpt_backend_request`` and additionally covers bound caps,
        which that function never sees.

        Args:
            options: One request-options surface, never mutated.

        Returns:
            Detached surface without ``max_tokens``, ``max_completion_tokens``
            or ``max_output_tokens``.
        """
        return {key: value for key, value in options.items() if key not in cls._CAP_KEYS}

    @classmethod
    def with_encrypted_reasoning_include(cls, *, include: object) -> list[str]:
        """Keep the caller's include order and pin the encrypted reasoning entry.

        Args:
            include: Caller or merged include value; ``None`` starts empty.

        Returns:
            Include list with ``reasoning.encrypted_content`` appended once
            when missing.

        Raises:
            ValueError: A non-list value or a non-string item is supplied.
        """
        if include is None:
            return [cls._ENCRYPTED_REASONING_INCLUDE]
        if not isinstance(include, list) or not all(isinstance(item, str) for item in include):
            raise ValueError("Invalid OpenAI include options.")
        result = list(include)
        if cls._ENCRYPTED_REASONING_INCLUDE not in result:
            result.append(cls._ENCRYPTED_REASONING_INCLUDE)
        return result


class ChatGPTCodexChatOpenAI(SequencedChatOpenAI):
    """Apply lifetime-pinned catalog policy to every ChatGPT/Codex Responses request."""

    _policy_model_name: Optional[str] = PrivateAttr(default=None)
    _policy_reasoning: Optional[ResolvedReasoningConfigDAO] = PrivateAttr(default=None)
    _policy_forbid_sampling: bool = PrivateAttr(default=False)
    _policy_prompt_cache_key: Optional[str] = PrivateAttr(default=None)

    @property
    def built_auth_type(self) -> AuthType:
        """Report the OAuth lane this client was pinned to at construction."""
        return AuthType.OAUTH

    def configure_request_policy(
        self,
        *,
        model_name: str,
        reasoning: ResolvedReasoningConfigDAO,
        forbid_sampling: bool,
        prompt_cache_key: str,
    ) -> None:
        """Pin factory policy once before tool binding for this client's lifetime.

        Args:
            model_name: Exact admitted API identity.
            reasoning: Resolved configuration copied before retention.
            forbid_sampling: Effective enabled profile restriction.
            prompt_cache_key: Factory-owned cache key re-pinned after the merge.

        Raises:
            ValueError: This client already has a policy.
        """
        if self._policy_reasoning is not None:
            raise ValueError("OpenAI request policy is already configured.")
        self._policy_reasoning = reasoning.model_copy(deep=True)
        self._policy_model_name = model_name
        self._policy_forbid_sampling = forbid_sampling
        self._policy_prompt_cache_key = prompt_cache_key

    def _require_request_policy(self) -> ResolvedReasoningConfigDAO:
        """Reject unconfigured adapter use before the SDK can construct a request."""
        if (
            self._policy_reasoning is None
            or self._policy_model_name is None
            or self._policy_prompt_cache_key is None
        ):
            raise ValueError("OpenAI request policy is not configured.")
        return self._policy_reasoning

    def _get_request_payload(
        self, input_: LanguageModelInput, *, stop: Optional[list[str]] = None, **kwargs: object
    ) -> dict[str, object]:
        """Protect the final merged request while delegating conversion to LangChain.

        Merge order (117.c.1 §5.3.3): validate the bound/call options, drop
        their caps, sanitize them, let the SDK merge constructor state, then
        sanitize and de-cap the merged payload and re-pin the Codex identity
        (model, reasoning, ``store=False``, encrypted include and the
        factory-owned ``prompt_cache_key`` inside ``extra_body``).

        Args:
            input_: SDK messages or prompt.
            stop: Existing optional stop input.
            kwargs: Bound/call options before SDK conversion.

        Returns:
            Detached Responses payload for the inherited transport.

        Raises:
            ValueError: Missing policy or invalid/conflicting caller options.
        """
        reasoning = self._require_request_policy()
        policy = ChatGPTCodexRequestPolicy
        policy.validate_caller_options(options=kwargs)
        options = policy.drop_output_caps(options=kwargs)
        options = policy.sanitize(options=options, forbid_sampling=self._policy_forbid_sampling)
        payload = super()._get_request_payload(input_=input_, stop=stop, **options)
        result = policy.sanitize(options=payload, forbid_sampling=self._policy_forbid_sampling)
        result = policy.drop_output_caps(options=result)
        result["model"] = self._policy_model_name
        result.pop("reasoning_effort", None)
        reasoning_payload = openai_reasoning_payload(reasoning=reasoning)
        if reasoning_payload is not None:
            result["reasoning"] = reasoning_payload
        else:
            result.pop("reasoning", None)
        result["store"] = False
        result["include"] = policy.with_encrypted_reasoning_include(include=result.get("include"))
        extra_body = result.get("extra_body")
        merged_extra = dict(extra_body) if isinstance(extra_body, Mapping) else {}
        merged_extra["prompt_cache_key"] = self._policy_prompt_cache_key
        result["extra_body"] = merged_extra
        return result


def build_protected_chatgpt_codex_chat_openai(
    *,
    model_name: str,
    cred: CredentialDAO,
    session_id: str,
    temperature: Optional[float],
    reasoning: ResolvedReasoningConfigDAO,
    model_kwargs: Optional[dict[str, Any]],
    streaming: bool,
    max_retries: int,
    http_async_client: Optional[httpx.AsyncClient],
    forbid_sampling: bool,
) -> ChatGPTCodexChatOpenAI:
    """Build a pinned ``ChatGPTCodexChatOpenAI`` for a required-Responses OAuth record.

    The caller's constructor nested body is validated before construction: a
    present ``model_kwargs.extra_body`` must be a detached string-key mapping
    without protected keys, because the SDK merges ``extra_body`` last and a
    nested ``model``, ``reasoning``, ``store``, ``include`` or cap key could
    otherwise overwrite a pinned field at the final merge. After construction
    the built body is verified to carry only the factory-owned
    ``prompt_cache_key``, so no caller key survived SDK field hoisting.

    Args:
        model_name: Exact admitted API identity.
        cred: Checked OAuth credential; the token is passed only to the SDK
            constructor and is never logged or echoed.
        session_id: Cache identity pinned into headers and ``extra_body``.
        temperature: Constructor temperature after factory sanitation.
        reasoning: Resolved configuration pinned for the client lifetime.
        model_kwargs: Caller constructor extras after factory sanitation.
        streaming: Streaming flag.
        max_retries: SDK retries after the initial request.
        http_async_client: Optional pre-built async client for transport injection.
        forbid_sampling: Effective enabled profile restriction.

    Returns:
        Configured adapter ready for inherited tool binding.

    Raises:
        ValueError: Protected nested keys, a malformed nested body, or a
            constructed body that lost the factory-owned ``prompt_cache_key``.
    """
    policy = ChatGPTCodexRequestPolicy
    extras = model_kwargs or {}
    if "extra_body" in extras:
        nested = extras["extra_body"]
        if not isinstance(nested, Mapping) or not all(isinstance(key, str) for key in nested):
            raise ValueError("Invalid OpenAI extra_body options.")
        forbidden = policy._PROTECTED_KEYS | policy._EXTRA_PROTECTED_KEYS | {"include", "instructions"}
        policy._require_no_conflicts(options=dict(nested), forbidden=forbidden)
    client = ChatGPTCodexChatOpenAI(
        **chatgpt_backend_client_fields(
            model_name=model_name,
            cred=cred,
            session_id=session_id,
            temperature=temperature,
            reasoning=reasoning,
            model_kwargs=model_kwargs,
            streaming=streaming,
            max_retries=max_retries,
            http_async_client=http_async_client,
        )
    )
    if client.extra_body != {"prompt_cache_key": session_id}:
        raise ValueError("OpenAI request options conflict with catalog policy.")
    client.configure_request_policy(
        model_name=model_name,
        reasoning=reasoning,
        forbid_sampling=forbid_sampling,
        prompt_cache_key=session_id,
    )
    return client
