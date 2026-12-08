"""ChatGPT/Codex OAuth post-merge protection (117.c.1).

The frozen golden literals below were captured from the unchanged legacy OAuth
lane before ``ChatGPTCodexChatOpenAI`` existed (spec A15). They prove the
normal OAuth wire for the existing required-Responses records does not move
when the protected adapter lands. Later sections prove the new policy: the
late merge is sanitized on enabled reasoning, protected keys are rejected on
every surface, bound output caps are dropped, and the built lane identity is
explicit.
"""

from __future__ import annotations

import json
from typing import Any, Optional

import httpx
import pytest

from pydantic import SecretStr

from src.agents.model_catalog.dao import ReasoningLevel
from src.auth.credential_store import CredentialStore
from tests.agents.providers.feature89_responses import answer_frames
from tests.agents.providers.test_openai_codex import _build_jwt, _oauth_cred

_A15_TOKEN: str = _build_jwt(
    claims={"https://api.openai.com/auth": {"chatgpt_account_id": "fixture-account-117"}}
)

_A15_ECHO_TOOL: dict[str, object] = {
    "type": "function",
    "name": "echo",
    "description": (
        "Echo the input text back unchanged. Used by the faux-provider test suite"
        " as a deterministic side-effect.\n\n    Args:\n        text (str): Text"
        " to echo.\n\n    Returns:\n        str: The input string verbatim."
    ),
    "parameters": {
        "properties": {"text": {"description": "Text to echo back unchanged.", "type": "string"}},
        "required": ["text"],
        "type": "object",
    },
}


def _a15_body(
    *, model_name: str, reasoning: dict[str, str], temperature: Optional[float]
) -> dict[str, object]:
    """Assemble one frozen A15 body; streaming replaces only the ``stream`` flag."""
    body: dict[str, object] = {
        "include": ["reasoning.encrypted_content"],
        "input": [{"content": "hello", "role": "user"}],
        "instructions": "fixture instructions",
        "model": model_name,
        "reasoning": reasoning,
        "store": False,
        "stream": False,
        "tools": [_A15_ECHO_TOOL],
        "prompt_cache_key": model_name,
    }
    if temperature is not None:
        body["temperature"] = temperature
    return body


# Frozen on the unchanged legacy OAuth builder (117.c.1 A15). ``temperature``
# is present only where today's body carries it (disabled reasoning).
_A15_BODIES: dict[tuple[str, str], dict[str, object]] = {
    ("gpt-6-luna", "off"): _a15_body(model_name="gpt-6-luna", reasoning={"effort": "none"}, temperature=0.1),
    ("gpt-6-luna", "medium"): _a15_body(
        model_name="gpt-6-luna",
        reasoning={"effort": "medium", "summary": "auto"},
        temperature=None,
    ),
    ("gpt-6.1-sol", "off"): _a15_body(
        model_name="gpt-6.1-sol",
        reasoning={"effort": "low", "summary": "auto"},
        temperature=None,
    ),
    ("gpt-6-sol", "high"): _a15_body(
        model_name="gpt-6-sol",
        reasoning={"effort": "high", "summary": "auto"},
        temperature=None,
    ),
}


def _a15_headers(*, model_name: str) -> dict[str, str]:
    """Assemble the frozen A15 identity headers for one model."""
    return {
        "authorization": f"Bearer {_A15_TOKEN}",
        "chatgpt-account-id": "fixture-account-117",
        "originator": "slo",
        "openai-beta": "responses=experimental",
        "session-id": model_name,
        "x-client-request-id": model_name,
    }


@pytest.mark.parametrize(
    "model_name,level",
    [
        ("gpt-6-luna", "off"),
        ("gpt-6-luna", "medium"),
        ("gpt-6.1-sol", "off"),
        ("gpt-6-sol", "high"),
    ],
)
@pytest.mark.parametrize("streaming", [False, True])
async def test_required_responses_oauth_normal_wire_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, model_name: str, level: ReasoningLevel, streaming: bool
) -> None:
    """The normal OAuth wire equals the body and headers frozen before the adapter (A15)."""
    from langchain_core.messages import HumanMessage, SystemMessage

    from src.agents.base import LLMFactory
    from src.agents.slo_agent.graph.service import adapt_chatgpt_backend_request
    from src.agents.tools.echo import echo_tool
    from tests.auth.test_credential_resolver import _reload_cfg

    monkeypatch.setenv("SLO_OPENAI_API_KEY", "")
    _reload_cfg()
    CredentialStore().persist(cred=_oauth_cred(access_token=_A15_TOKEN))
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Serve one complete synthetic answer stream on the Codex lane."""
        requests.append(request)
        frames = answer_frames(model_name=model_name)
        if not streaming:
            completed = json.loads(frames.decode().split("data: ")[-1])["response"]
            return httpx.Response(status_code=200, json=completed)
        return httpx.Response(status_code=200, headers={"Content-Type": "text/event-stream"}, content=frames)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler=respond)) as client:
        result = LLMFactory.create(
            model_name=model_name, reasoning_level=level, streaming=streaming, http_async_client=client
        )
        bound = result.llm.bind_tools(tools=[echo_tool])
        messages, options = adapt_chatgpt_backend_request(
            llm=result.llm,
            messages=[SystemMessage(content="fixture instructions"), HumanMessage(content="hello")],
            kwargs={"max_tokens": 128000},
        )
        await bound.ainvoke(input=messages, **options)
    assert len(requests) == 1
    request = requests[0]
    assert str(request.url) == "https://chatgpt.com/backend-api/codex/responses"
    expected = {**_A15_BODIES[(model_name, level)], "stream": streaming}
    assert json.loads(request.content) == expected
    headers = {name.lower(): value for name, value in request.headers.items()}
    assert {name: headers[name] for name in _a15_headers(model_name=model_name)} == _a15_headers(
        model_name=model_name
    )


@pytest.mark.parametrize("model_name", ["gpt-5.4", "gpt-6-astra", "gpt-6-luna"])
def test_protected_oauth_adapter_scope_is_required_responses_only(
    monkeypatch: pytest.MonkeyPatch, model_name: str
) -> None:
    """Only required-Responses records build the protected OAuth adapter (A17)."""
    from src.agents.base import LLMFactory
    from src.agents.providers.openai_responses_sequencing import SequencedChatOpenAI
    from tests.auth.test_credential_resolver import _reload_cfg

    monkeypatch.setenv("SLO_OPENAI_API_KEY", "")
    _reload_cfg()
    CredentialStore().persist(cred=_oauth_cred(access_token=_A15_TOKEN))
    result = LLMFactory.create(model_name=model_name, reasoning_level="off", streaming=False)
    if model_name == "gpt-6-luna":
        from src.agents.providers.openai_codex_policy import ChatGPTCodexChatOpenAI

        assert isinstance(result.llm, ChatGPTCodexChatOpenAI)
    else:
        assert type(result.llm) is SequencedChatOpenAI


def _persist_oauth(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route the factory onto the OAuth lane with synthetic credentials."""
    from tests.auth.test_credential_resolver import _reload_cfg

    monkeypatch.setenv("SLO_OPENAI_API_KEY", "")
    _reload_cfg()
    CredentialStore().persist(cred=_oauth_cred(access_token=_A15_TOKEN))


def _answer_transport(
    requests: list[httpx.Request], *, model_name: str, streaming: bool = True
) -> httpx.MockTransport:
    """Serve one complete synthetic answer and record the request."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Capture the request and answer on the Codex lane."""
        requests.append(request)
        frames = answer_frames(model_name=model_name)
        if not streaming:
            completed = json.loads(frames.decode().split("data: ")[-1])["response"]
            return httpx.Response(status_code=200, json=completed)
        return httpx.Response(
            status_code=200,
            headers={"Content-Type": "text/event-stream"},
            content=frames,
        )

    return httpx.MockTransport(handler=respond)


def _reject_transport(requests: list[httpx.Request]) -> httpx.MockTransport:
    """Record any attempted HTTP as a failure; the policy must reject before it."""

    def reject(request: httpx.Request) -> httpx.Response:
        """Fail the test on any attempted transport."""
        requests.append(request)
        raise AssertionError("unexpected transport")

    return httpx.MockTransport(handler=reject)


_CODEX_URL = "https://chatgpt.com/backend-api/codex/responses"


@pytest.mark.parametrize(
    "model_name,level",
    [("gpt-6.1-terra", "off"), ("gpt-6.2-sol", "off"), ("gpt-6-luna", "medium")],
)
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("surface", ["bind", "call", "bind_extra_body", "call_extra_body"])
async def test_enabled_reasoning_sanitizes_late_oauth_merge(
    monkeypatch: pytest.MonkeyPatch,
    model_name: str,
    level: ReasoningLevel,
    streaming: bool,
    surface: str,
) -> None:
    """Bound, call-time and extra_body sampling never reach the OAuth wire (A7)."""
    from copy import deepcopy

    from langchain_core.messages import HumanMessage

    from src.agents.base import LLMFactory

    _persist_oauth(monkeypatch)
    options: dict[str, object] = {
        "temperature": 0.6,
        "top_p": 0.7,
        "top_logprobs": 2,
    }
    if surface.endswith("extra_body"):
        options = {"extra_body": dict(options)}
    options["include"] = ["message.output_text.logprobs"]
    before = deepcopy(options)
    requests: list[httpx.Request] = []
    async with httpx.AsyncClient(
        transport=_answer_transport(requests, model_name=model_name, streaming=streaming)
    ) as client:
        result = LLMFactory.create(
            model_name=model_name, reasoning_level=level, streaming=streaming, http_async_client=client
        )
        if surface.startswith("bind"):
            llm = result.llm.bind(**options)
            answer = await llm.ainvoke(input=[HumanMessage(content="hello")])
        else:
            answer = await result.llm.ainvoke(
                input=[HumanMessage(content="hello")], config=None, stop=None, **options
            )
    assert "complete-89" in str(answer.content)
    assert len(requests) == 1
    request = requests[0]
    assert str(request.url) == _CODEX_URL
    body = json.loads(request.content)
    assert not {"temperature", "top_p", "top_logprobs", "logprobs"}.intersection(body)
    assert body["include"] == ["reasoning.encrypted_content"]
    assert body["reasoning"] == _expected_codex_reasoning(model_name=model_name, level=level)
    assert body["store"] is False
    assert body["prompt_cache_key"] == model_name
    assert options == before


def _expected_codex_reasoning(*, model_name: str, level: str) -> dict[str, str]:
    """Expected Codex wire reasoning for the A7 matrix."""
    if level == "off":
        return {"effort": "low", "summary": "auto"}
    return {"effort": level, "summary": "auto"}


_CODEX_TOP_PROTECTED: tuple[str, ...] = (
    "model",
    "model_name",
    "reasoning",
    "reasoning_effort",
    "use_responses_api",
    "output_version",
    "api_key",
    "openai_api_key",
    "base_url",
    "openai_api_base",
    "client",
    "async_client",
    "root_client",
    "root_async_client",
    "http_client",
    "http_async_client",
    "default_headers",
    "extra_headers",
    "store",
    "prompt_cache_key",
)

_CODEX_NESTED_EXTRA_PROTECTED: tuple[str, ...] = (
    "tools",
    "input",
    "messages",
    "stream",
    "extra_body",
    "max_tokens",
    "max_completion_tokens",
    "max_output_tokens",
    "include",
    "instructions",
)


@pytest.mark.parametrize(
    "model_name,level",
    [("gpt-6.1-terra", "off"), ("gpt-6.2-sol", "off"), ("gpt-6-luna", "medium")],
)
@pytest.mark.parametrize("key", _CODEX_TOP_PROTECTED)
@pytest.mark.parametrize("surface", ["bind", "call"])
async def test_oauth_rejects_protected_merge_surfaces(
    monkeypatch: pytest.MonkeyPatch, model_name: str, level: ReasoningLevel, key: str, surface: str
) -> None:
    """Each protected top-level key raises the fixed error with zero HTTP (A7b)."""
    from copy import deepcopy

    from langchain_core.messages import HumanMessage

    from src.agents.base import LLMFactory

    _persist_oauth(monkeypatch)
    options: dict[str, object] = {key: "fixture-protected"}
    before = deepcopy(options)
    requests: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=_reject_transport(requests)) as client:
        result = LLMFactory.create(
            model_name=model_name, reasoning_level=level, streaming=False, http_async_client=client
        )
        with pytest.raises(
            ValueError, match=r"^OpenAI request options conflict with catalog policy\.$"
        ) as exc_info:
            if surface == "bind":
                await result.llm.bind(**options).ainvoke(input=[HumanMessage(content="hello")])
            else:
                await result.llm.ainvoke(
                    input=[HumanMessage(content="hello")], config=None, stop=None, **options
                )
    assert not requests
    assert options == before
    assert "fixture-protected" not in str(exc_info.value)


@pytest.mark.parametrize(
    "model_name,level",
    [("gpt-6.1-terra", "off"), ("gpt-6.2-sol", "off"), ("gpt-6-luna", "medium")],
)
@pytest.mark.parametrize("key", _CODEX_TOP_PROTECTED + _CODEX_NESTED_EXTRA_PROTECTED)
@pytest.mark.parametrize("surface", ["bind_extra_body", "call_extra_body"])
async def test_oauth_rejects_protected_nested_extra_body(
    monkeypatch: pytest.MonkeyPatch, model_name: str, level: ReasoningLevel, key: str, surface: str
) -> None:
    """Each protected nested extra_body key raises the fixed error with zero HTTP (A7b)."""
    from copy import deepcopy

    from langchain_core.messages import HumanMessage

    from src.agents.base import LLMFactory

    _persist_oauth(monkeypatch)
    value: object = ["message.output_text.logprobs"] if key == "include" else "fixture-protected"
    options: dict[str, object] = {"extra_body": {key: value}}
    before = deepcopy(options)
    requests: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=_reject_transport(requests)) as client:
        result = LLMFactory.create(
            model_name=model_name, reasoning_level=level, streaming=False, http_async_client=client
        )
        with pytest.raises(
            ValueError, match=r"^OpenAI request options conflict with catalog policy\.$"
        ) as exc_info:
            if surface == "bind_extra_body":
                await result.llm.bind(**options).ainvoke(input=[HumanMessage(content="hello")])
            else:
                await result.llm.ainvoke(
                    input=[HumanMessage(content="hello")], config=None, stop=None, **options
                )
    assert not requests
    assert options == before
    assert "fixture-protected" not in str(exc_info.value)


async def test_disabled_reasoning_keeps_late_sampling_on_oauth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disabled OAuth reasoning keeps late sampling and pins the encrypted include (A8)."""
    from copy import deepcopy

    from langchain_core.messages import HumanMessage

    from src.agents.base import LLMFactory

    _persist_oauth(monkeypatch)
    options: dict[str, object] = {"temperature": 0.6, "top_p": 0.7, "top_logprobs": 2}
    before = deepcopy(options)
    requests: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=_answer_transport(requests, model_name="gpt-6-luna")) as client:
        result = LLMFactory.create(
            model_name="gpt-6-luna", reasoning_level="off", streaming=True, http_async_client=client
        )
        answer = await result.llm.bind(**options).ainvoke(input=[HumanMessage(content="hello")])
    assert "complete-89" in str(answer.content)
    assert len(requests) == 1
    body = json.loads(requests[0].content)
    assert body["reasoning"] == {"effort": "none"}
    assert body["temperature"] == 0.6
    assert body["top_p"] == 0.7
    assert body["top_logprobs"] == 2
    assert body["include"] == ["reasoning.encrypted_content"]
    assert body["store"] is False
    assert body["prompt_cache_key"] == "gpt-6-luna"
    assert options == before


async def test_policy_lifecycle_and_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unconfigured and double-configured adapters fail; include helpers are exact (A16)."""
    from langchain_core.messages import HumanMessage

    from src.agents.providers.openai_codex import chatgpt_backend_client_fields
    from src.agents.providers.openai_codex_policy import (
        ChatGPTCodexChatOpenAI,
        ChatGPTCodexRequestPolicy,
    )
    from src.agents.reasoning_capabilities import ResolvedReasoningConfigDAO

    cred = _oauth_cred(access_token=_A15_TOKEN)
    client = ChatGPTCodexChatOpenAI(
        **chatgpt_backend_client_fields(model_name="gpt-6-luna", cred=cred, session_id="fixture-117")
    )
    with pytest.raises(ValueError, match=r"^OpenAI request policy is not configured\.$"):
        await client.ainvoke(input=[HumanMessage(content="hello")])
    reasoning = ResolvedReasoningConfigDAO(
        enabled=True,
        requested_level="off",
        active_level="off",
        provider_effort="low",
        provider_summary_mode="auto",
    )
    client.configure_request_policy(
        model_name="gpt-6-luna",
        reasoning=reasoning,
        forbid_sampling=True,
        prompt_cache_key="fixture-117",
    )
    assert client._policy_reasoning is not reasoning
    retained = client._policy_reasoning
    assert retained is not None
    reasoning.provider_effort = "high"
    assert retained.provider_effort == "low"
    with pytest.raises(ValueError, match=r"^OpenAI request policy is already configured\.$"):
        client.configure_request_policy(
            model_name="gpt-6-luna",
            reasoning=reasoning,
            forbid_sampling=True,
            prompt_cache_key="fixture-117",
        )

    policy = ChatGPTCodexRequestPolicy
    assert policy.drop_output_caps(options={}) == {}
    assert policy.drop_output_caps(
        options={"max_tokens": 1, "max_completion_tokens": 2, "max_output_tokens": 3, "keep": 4}
    ) == {"keep": 4}
    assert policy.with_encrypted_reasoning_include(include=None) == ["reasoning.encrypted_content"]
    assert policy.with_encrypted_reasoning_include(include=[]) == ["reasoning.encrypted_content"]
    assert policy.with_encrypted_reasoning_include(include=["x"]) == [
        "x",
        "reasoning.encrypted_content",
    ]
    assert policy.with_encrypted_reasoning_include(include=["reasoning.encrypted_content"]) == [
        "reasoning.encrypted_content"
    ]
    caller = ["x"]
    result = policy.with_encrypted_reasoning_include(include=caller)
    assert caller == ["x"] and result is not caller
    with pytest.raises(ValueError, match=r"^Invalid OpenAI include options\.$"):
        policy.with_encrypted_reasoning_include(include="bad")


async def test_built_auth_type_and_bound_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lane identity is explicit and bound caps never reach the OAuth wire (A18)."""
    from langchain_core.messages import HumanMessage

    from src.agents.base import LLMFactory
    from src.agents.providers.openai_codex import BuiltOpenAICredentialLane
    from src.agents.providers.openai_platform import OpenAIPlatformChatOpenAI
    from src.agents.providers.openai_responses_sequencing import SequencedChatOpenAI
    from src.auth.credential_dao import AuthType
    from tests.auth.test_credential_resolver import _reload_cfg

    _persist_oauth(monkeypatch)
    requests: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=_answer_transport(requests, model_name="gpt-6.1-terra")) as client:
        oauth_result = LLMFactory.create(
            model_name="gpt-6.1-terra", reasoning_level="off", streaming=True, http_async_client=client
        )
        assert isinstance(oauth_result.llm, BuiltOpenAICredentialLane)
        assert oauth_result.llm.built_auth_type is AuthType.OAUTH
        for cap in ({"max_tokens": 10}, {"max_output_tokens": 10}):
            answer = await oauth_result.llm.bind(**cap).ainvoke(input=[HumanMessage(content="hello")])
            assert "complete-89" in str(answer.content)
    assert len(requests) == 2
    for request in requests:
        body = json.loads(request.content)
        assert not {"max_tokens", "max_completion_tokens", "max_output_tokens"}.intersection(body)
        assert body["reasoning"] == {"effort": "low", "summary": "auto"}

    monkeypatch.setenv("SLO_OPENAI_API_KEY", "fixture-openai-117")
    _reload_cfg()
    api_result = LLMFactory.create(model_name="gpt-6.1-terra", reasoning_level="off", streaming=False)
    assert isinstance(api_result.llm, OpenAIPlatformChatOpenAI)
    assert isinstance(api_result.llm, BuiltOpenAICredentialLane)
    assert api_result.llm.built_auth_type is AuthType.API_KEY
    assert not isinstance(
        SequencedChatOpenAI(
            model="gpt-5.4",
            api_key=SecretStr("fixture-openai-117"),
            http_async_client=httpx.AsyncClient(transport=_reject_transport([])),
        ),
        BuiltOpenAICredentialLane,
    )


@pytest.mark.parametrize(
    "model_name", ["gpt-6-luna", "gpt-6.1-sol", "gpt-6-sol", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-terra"]
)
@pytest.mark.parametrize(
    "key",
    [
        "model",
        "reasoning",
        "store",
        "prompt_cache_key",
        "include",
        "instructions",
        "max_tokens",
        "max_completion_tokens",
        "max_output_tokens",
        "tools",
    ],
)
def test_oauth_constructor_nested_body_cannot_bypass_pins_or_caps(
    monkeypatch: pytest.MonkeyPatch, model_name: str, key: str
) -> None:
    """Constructor nested protected keys raise the fixed policy error, never a client (A19)."""
    from copy import deepcopy

    from src.agents.base import LLMFactory

    _persist_oauth(monkeypatch)
    options: dict[str, object] = {"extra_body": {key: "fixture-secret"}}
    before = deepcopy(options)
    requests: list[httpx.Request] = []
    with pytest.raises(
        ValueError, match=r"^OpenAI request options conflict with catalog policy\.$"
    ) as exc_info:
        LLMFactory.create(
            model_name=model_name,
            reasoning_level="off",
            streaming=False,
            model_kwargs=options,
            http_async_client=httpx.AsyncClient(transport=_reject_transport(requests)),
        )
    assert not requests
    assert options == before
    assert "fixture-secret" not in str(exc_info.value)


@pytest.mark.parametrize("body", [["x"], {1: "x"}])
def test_oauth_constructor_nested_body_malformed_shape(monkeypatch: pytest.MonkeyPatch, body: object) -> None:
    """A malformed constructor nested body raises the fixed invalid-body error (A19)."""
    from copy import deepcopy

    from src.agents.base import LLMFactory

    _persist_oauth(monkeypatch)
    options: dict[str, object] = {"extra_body": body}
    before = deepcopy(options)
    with pytest.raises(ValueError, match=r"^Invalid OpenAI extra_body options\.$"):
        LLMFactory.create(
            model_name="gpt-6.1-terra",
            reasoning_level="off",
            streaming=False,
            model_kwargs=options,
            http_async_client=httpx.AsyncClient(transport=_reject_transport([])),
        )
    assert options == before


def test_oauth_constructor_nested_body_present_none_is_not_a_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A present ``None`` nested body is rejected before any HTTP (A19).

    Characterization note: the locked SDK (langchain_openai 0.3.35) already
    rejects every present ``model_kwargs.extra_body`` — including ``None`` —
    with its duplicate-field error, because the factory always supplies its
    own ``extra_body``. The adapter's guard runs first with the fixed
    invalid-body error, so this row asserts the new precedence truthfully and
    does not claim a RED that never existed.
    """
    from src.agents.base import LLMFactory

    _persist_oauth(monkeypatch)
    with pytest.raises(ValueError, match=r"^Invalid OpenAI extra_body options\.$"):
        LLMFactory.create(
            model_name="gpt-6.1-terra",
            reasoning_level="off",
            streaming=False,
            model_kwargs={"extra_body": None},
            http_async_client=httpx.AsyncClient(transport=_reject_transport([])),
        )


def test_oauth_constructor_nested_allowed_key_retains_sdk_duplicate_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An allowed nested sampling key keeps the SDK's duplicate-field error (A19)."""
    from src.agents.base import LLMFactory

    _persist_oauth(monkeypatch)
    with pytest.raises(ValueError, match="Found extra_body supplied twice"):
        LLMFactory.create(
            model_name="gpt-6.1-terra",
            reasoning_level="off",
            streaming=False,
            model_kwargs={"extra_body": {"temperature": 0.9}},
        )
