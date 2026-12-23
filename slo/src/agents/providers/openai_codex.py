"""OpenAI ChatGPT-subscription Responses lane (feature 07).

Wires ``langchain_openai.ChatOpenAI`` against the ChatGPT backend by
overriding ``openai_api_base`` and supplying the identity headers
ChatGPT requires (``chatgpt-account-id``, ``originator``,
``OpenAI-Beta``, ``session-id``, ``x-client-request-id``) plus the
Responses-API body shape switches (``use_responses_api=True``,
``output_version="responses/v1"``, ``store=False``, ``include=[...]``).

The pair of public surfaces is intentionally tiny:

- ``extract_chatgpt_account_id`` — decode the OAuth JWT and pull the
  ``chatgpt_account_id`` claim out of it. Required for the
  ``chatgpt-account-id`` header that routes the request to the ChatGPT
  subscription quota lane.
- ``build_chatgpt_backed_chat_openai`` — assemble a ready-to-bind
  ``ChatOpenAI`` configured for that lane. The LangChain agent loop
  does not need to know which lane it is on.

Background: ChatGPT-subscription OAuth tokens carry zero quota on
``api.openai.com``; they bill against the user's ChatGPT plan via the
``chatgpt.com/backend-api`` lane. See ``docs/RESEARCH.md`` "Two OpenAI lanes"
and the parent spec at
``specifications/07-slo-openai-codex-responses-provider/``.
"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any, Optional

import openai
from langchain_openai import ChatOpenAI
from pydantic import SecretStr
from typing import Protocol, runtime_checkable

from src.agents.providers.openai_responses_sequencing import SequencedChatOpenAI
from src.agents.reasoning_capabilities import ResolvedReasoningConfigDAO
from src.auth.credential_dao import AuthType, CredentialDAO

__all__ = [
    "BuiltOpenAICredentialLane",
    "build_chatgpt_backed_chat_openai",
    "chatgpt_backend_client_fields",
    "extract_chatgpt_account_id",
    "openai_reasoning_payload",
]


class ModelOwnedAsyncHttpxClient(openai.DefaultAsyncHttpxClient):
    """Async HTTP client owned by exactly one ChatGPT-lane chat model.

    Without an injected client, ``ChatOpenAI`` borrows a process-wide
    ``lru_cache``-d httpx client keyed by base URL. Closing one model's SDK
    client (``root_async_client.close()``) would then close the client every
    later ChatGPT-lane model in the process sends through. Giving each model
    its own client keeps release local to its owner, the same ownership the
    OpenAI SDK applies to clients it builds itself.
    """

    def __del__(self) -> None:
        """Release pooled connections when the owning model is collected.

        Mirrors the OpenAI SDK's own client wrapper: schedule ``aclose`` on
        the running loop, and leave socket cleanup to the interpreter when no
        loop is running.
        """
        if self.is_closed:
            return
        try:
            asyncio.get_running_loop().create_task(self.aclose())
        except Exception:  # noqa: S110 - finalizers must never raise
            pass


@runtime_checkable
class BuiltOpenAICredentialLane(Protocol):
    """An OpenAI chat model that knows which credential lane it was built on."""

    @property
    def built_auth_type(self) -> AuthType:
        """Credential lane pinned at construction for this client's lifetime."""


_CHATGPT_BACKEND_BASE_URL: str = "https://chatgpt.com/backend-api/codex"
"""Base URL for the ChatGPT backend Responses API.

``openai-python`` POSTs to ``{base_url}/responses`` for Responses-mode
calls, so this resolves to
``https://chatgpt.com/backend-api/codex/responses`` — byte-for-byte the
URL pi-ai's ``openai-codex-responses`` provider uses.
"""

_JWT_AUTH_CLAIM_PATH: str = "https://api.openai.com/auth"
"""Top-level claim key inside the OAuth JWT payload.

OpenAI namespaces the ChatGPT-account claims under a URL-shaped key so
they cannot collide with first-class OIDC claims. The value at this
key is a nested object that includes ``chatgpt_account_id`` and
``chatgpt_plan_type``.
"""

_ORIGINATOR: str = "slo"
"""Client identifier sent in the ``originator`` header.

OpenAI uses this for support-side request attribution. pi-ai sends
``pi``; we send ``slo``. The value is opaque to quota routing.
"""


def extract_chatgpt_account_id(*, access_token: str) -> str:
    """Decode the OAuth JWT payload and return the ``chatgpt_account_id`` claim.

    Args:
        access_token (str): The Codex OAuth JWT.

    Returns:
        str: The ChatGPT account id claim required for the
            ``chatgpt-account-id`` header.

    Raises:
        ValueError: When the token is not a JWT, the payload does not
            decode, or the expected claim is missing.
    """
    parts: list[str] = access_token.split(".")
    if len(parts) != 3:
        raise ValueError("OpenAI OAuth access token is not a JWT.")
    padded: str = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        # ``Any`` is required because JWT payloads are untyped JSON.
        payload: dict[str, Any] = json.loads(base64.urlsafe_b64decode(padded))
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError("OpenAI OAuth JWT payload did not decode.") from exc
    claim: Optional[dict[str, Any]] = payload.get(_JWT_AUTH_CLAIM_PATH)
    account_id: Optional[str] = (claim or {}).get("chatgpt_account_id")
    if not account_id:
        raise ValueError("OpenAI OAuth JWT does not carry the chatgpt_account_id claim.")
    return account_id


def openai_reasoning_payload(
    *,
    reasoning: Optional[ResolvedReasoningConfigDAO],
) -> Optional[dict[str, str]]:
    """Build the OpenAI Responses ``reasoning`` payload from resolved config.

    Args:
        reasoning (Optional[ResolvedReasoningConfigDAO]): Resolved
            reasoning config for the active model.

    Returns:
        Optional[dict[str, str]]: OpenAI ``reasoning`` payload, or
            ``None`` when disabled reasoning has no explicit effort mapping.

    Raises:
        ValueError: If reasoning is enabled but no provider effort is
            available.
    """
    if reasoning is None:
        return None
    if reasoning.provider_effort is None:
        if reasoning.enabled:
            raise ValueError("Resolved OpenAI reasoning config is missing provider_effort.")
        return None
    payload: dict[str, str] = {"effort": reasoning.provider_effort}
    if reasoning.enabled and reasoning.provider_summary_mode is not None:
        payload["summary"] = reasoning.provider_summary_mode
    return payload


def build_chatgpt_backed_chat_openai(
    *,
    model_name: str,
    cred: CredentialDAO,
    session_id: str,
    temperature: Optional[float] = None,
    reasoning: Optional[ResolvedReasoningConfigDAO] = None,
    model_kwargs: Optional[dict[str, Any]] = None,
    streaming: bool = True,
    max_retries: int = 3,
    http_async_client: Optional[Any] = None,
) -> ChatOpenAI:
    """Build a ``ChatOpenAI`` that targets ``chatgpt.com/backend-api/codex/responses``.

    The returned chat model is byte-compatible with pi-ai's
    ``openai-codex-responses`` request shape (Responses API body,
    ``store: false``, ``include: ["reasoning.encrypted_content"]``, flat
    ``function`` tool encoding, ``function_call`` / ``function_call_output``
    input items) so the same JWT bills against the user's ChatGPT
    subscription quota.

    Args:
        model_name (str): The OpenAI model identifier (e.g. ``gpt-5``).
        cred (CredentialDAO): The persisted OAuth credential. Its
            ``access_token`` is decoded once to extract the
            ``chatgpt-account-id`` header.
        session_id (str): Active ``SloAgentSession.session_id``,
            threaded into the ``session-id`` and ``x-client-request-id``
            headers so backend prompt caching is attributable.
        temperature (Optional[float]): Forwarded to ``ChatOpenAI``.
        reasoning (Optional[ResolvedReasoningConfigDAO]): Resolved
            provider-ready reasoning config.
        model_kwargs (Optional[dict[str, Any]]): Optional caller-supplied
            extra request kwargs. Copied before forwarding; the builder never
            mutates the caller's mapping and never decides which values are
            forbidden (that policy lives in the factory).
        streaming (bool): Streaming flag. Defaults to ``True`` so the
            ReAct loop sees deltas as they arrive.
        max_retries (int): SDK retries after the initial request. Defaults to 3.
        http_async_client (Optional[Any]): Optional pre-built
            ``httpx.AsyncClient``. Wired through to the underlying
            ``openai-python`` client so tests can inject a
            ``MockTransport`` and capture the outbound request. ``None``
            gives the model its own ``ModelOwnedAsyncHttpxClient``.

    Returns:
        ChatOpenAI: A ready-to-bind chat model configured for the
            ChatGPT-backend Responses lane.
    """
    return SequencedChatOpenAI(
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


def chatgpt_backend_client_fields(
    *,
    model_name: str,
    cred: CredentialDAO,
    session_id: str,
    temperature: Optional[float] = None,
    reasoning: Optional[ResolvedReasoningConfigDAO] = None,
    model_kwargs: Optional[dict[str, Any]] = None,
    streaming: bool = True,
    max_retries: int = 3,
    http_async_client: Optional[Any] = None,
) -> dict[str, Any]:
    """Assemble the exact SDK constructor fields for the ChatGPT backend lane.

    Single owner of the Codex base URL, identity headers and Responses body
    switches. ``build_chatgpt_backed_chat_openai`` and the protected adapter
    builder in ``openai_codex_policy`` both consume this mapping, so the two
    lanes cannot drift apart.

    Args:
        model_name (str): The OpenAI model identifier (e.g. ``gpt-5``).
        cred (CredentialDAO): The persisted OAuth credential. Its
            ``access_token`` is decoded once to extract the
            ``chatgpt-account-id`` header.
        session_id (str): Active ``SloAgentSession.session_id``,
            threaded into the ``session-id`` and ``x-client-request-id``
            headers so backend prompt caching is attributable.
        temperature (Optional[float]): Forwarded to the SDK constructor.
        reasoning (Optional[ResolvedReasoningConfigDAO]): Resolved
            provider-ready reasoning config.
        model_kwargs (Optional[dict[str, Any]]): Optional caller-supplied
            extra request kwargs. Copied before forwarding; the builder never
            mutates the caller's mapping.
        streaming (bool): Streaming flag.
        max_retries (int): SDK retries after the initial request.
        http_async_client (Optional[Any]): Optional pre-built
            ``httpx.AsyncClient`` so tests can inject a ``MockTransport``.
            ``None`` builds a fresh ``ModelOwnedAsyncHttpxClient`` so the
            model never shares a process-wide cached client.

    Returns:
        dict[str, Any]: Keyword arguments for a ``ChatOpenAI`` subclass.
    """
    account_id: str = extract_chatgpt_account_id(access_token=cred.access_token)
    return {
        "model": model_name,
        "api_key": SecretStr(cred.access_token),
        "base_url": _CHATGPT_BACKEND_BASE_URL,
        "default_headers": {
            "chatgpt-account-id": account_id,
            "originator": _ORIGINATOR,
            "OpenAI-Beta": "responses=experimental",
            "session-id": session_id,
            "x-client-request-id": session_id,
        },
        "use_responses_api": True,
        "output_version": "responses/v1",
        "store": False,
        "include": ["reasoning.encrypted_content"],
        "reasoning": openai_reasoning_payload(reasoning=reasoning),
        "temperature": temperature,
        "model_kwargs": dict(model_kwargs or {}),
        "streaming": streaming,
        "max_retries": max_retries,
        "extra_body": {"prompt_cache_key": session_id},
        "http_async_client": (
            http_async_client if http_async_client is not None else ModelOwnedAsyncHttpxClient()
        ),
    }
