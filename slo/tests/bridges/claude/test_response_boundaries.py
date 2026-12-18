"""Unsafe native boundaries must not reach the real graph executor."""

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from tests.cli.test_claude_bridge import ScriptedClaudeTransport, ToolRoundTransport, scripted_adapter_class
from src.agents.slo_agent.sessions.dao import SessionConfigDAO
from src.agents.slo_agent.sessions.service import SloAgentSession
from src.agents.slo_agent.history.filesystem_store import FilesystemSessionHistoryStore
from src.cli.headless import HeadlessRunner
from langchain_core.messages import AIMessage, HumanMessage
from src.bridges.claude.bridge import SloClaudeBridge
from src.bridges.claude.sdk.exceptions import ClaudeBridgeError
from src.bridges.claude.sdk.dao import ClaudeBridgeConfigurationDAO, ClaudeTextDAO
from src.bridges.dao import SloBridgeSessionOptionsDAO

BUILTIN_INPUT: dict[str, Any] = {"command": "ls"}


class InvalidBoundaryTransport(ScriptedClaudeTransport):
    """Emit malformed native responses through the official SDK parser."""

    def __init__(self, *, fault: str) -> None:
        """Select a finite protocol violation, without opening native I/O."""
        super().__init__()
        self.fault = fault

    async def write(self, data: str) -> None:
        """Answer control requests but never dispatch a real filesystem callback."""
        message = json.loads(data)
        if message["type"] != "user":
            await super().write(data=data)
            return
        self.prompts.append(message["message"]["content"])
        start = {"type": "message_start", "message": {"id": "response", "role": "assistant"}}
        block: dict[str, Any] = {
            "type": "content_block_start",
            "index": 0,
            "content_block": {
                "type": "tool_use",
                "id": "native-call",
                "name": "mcp__slo__read",
                "input": {"path": "missing"},
            },
        }
        events: list[dict[str, Any]] = [start, block]
        if self.fault.startswith("nonfinite-"):
            number = self.fault.removeprefix("nonfinite-")
            events.extend(
                [
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": '{"path": "missing", "nested": [' + number + "]}",
                        },
                    },
                    {"type": "content_block_stop", "index": 0},
                    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
                    {"type": "message_stop"},
                ]
            )
        elif self.fault == "retention-limit":
            events.append(
                {
                    "type": "content_block_stop",
                    "index": 0,
                }
            )
            events.append(
                {
                    "type": "content_block_start",
                    "index": 1,
                    "content_block": {
                        "type": "thinking",
                        "thinking": "",
                        "signature": "x" * (8 * 1024 * 1024),
                    },
                }
            )
        elif self.fault == "malformed-delta":
            events.append({"type": "content_block_delta", "index": 0, "delta": None})
        elif self.fault in {
            "unknown-raw-block",
            "mixed-raw-block",
            "malformed-raw-content",
            "malformed-raw-block",
        }:
            events.extend(
                [
                    {"type": "content_block_stop", "index": 0},
                    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
                    {"type": "message_stop"},
                ]
            )
        elif self.fault == "overlap":
            events.append(start)
        elif self.fault == "duplicate-index":
            events.append(block)
        elif self.fault == "delta-after-stop":
            events.extend(
                [
                    {"type": "content_block_stop", "index": 0},
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "input_json_delta", "partial_json": "{}"},
                    },
                ]
            )
        elif self.fault == "unknown-stop":
            events.append({"type": "content_block_stop", "index": 9})
        elif self.fault == "max-tokens":
            events.extend(
                [
                    {"type": "content_block_stop", "index": 0},
                    {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}},
                    {"type": "message_stop"},
                ]
            )
        elif self.fault in {"non-object-json", "duplicate-id"}:
            if self.fault == "non-object-json":
                events.append(
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "input_json_delta", "partial_json": "[]"},
                    }
                )
            events.append({"type": "content_block_stop", "index": 0})
            if self.fault != "non-object-json":
                events.extend(
                    [
                        {
                            "type": "content_block_start",
                            "index": 1,
                            "content_block": {
                                "type": "tool_use",
                                "id": "native-call",
                                "name": "mcp__slo__read",
                                "input": {},
                            },
                        },
                        {"type": "content_block_stop", "index": 1},
                    ]
                )
            events.extend(
                [{"type": "message_delta", "delta": {"stop_reason": "tool_use"}}, {"type": "message_stop"}]
            )
        elif self.fault in {"mixed-non-object-builtin", "mixed-conflicting-builtin-echo"}:
            # A valid Slo read plus a Bash attempt that makes the whole response unsafe.
            malformed = self.fault == "mixed-non-object-builtin"
            events.extend(
                [
                    {"type": "content_block_stop", "index": 0},
                    {
                        "type": "content_block_start",
                        "index": 1,
                        "content_block": {
                            "type": "tool_use",
                            "id": "builtin-call",
                            "name": "Bash",
                            "input": {} if malformed else BUILTIN_INPUT,
                        },
                    },
                    *(
                        [
                            {
                                "type": "content_block_delta",
                                "index": 1,
                                "delta": {"type": "input_json_delta", "partial_json": "[]"},
                            }
                        ]
                        if malformed
                        else []
                    ),
                    {"type": "content_block_stop", "index": 1},
                    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
                    {"type": "message_stop"},
                ]
            )
        elif self.fault == "unfinished-block":
            events.append({"type": "message_stop"})
        elif self.fault in {
            "identity-false",
            "identity-zero",
            "identity-list",
            "identity-dict",
            "boolean-true",
            "boolean-false",
            "wire-stopped",
            "wire-partial",
            "stream-session",
            "stream-parent",
            "echo-session",
            "echo-parent",
        }:
            if self.fault.startswith("wire-"):
                field = "stopped" if self.fault == "wire-stopped" else "partial_json"
                block["content_block"][field] = True if self.fault == "wire-stopped" else "{}"
            if self.fault.startswith("boolean-"):
                block["content_block"]["input"] = {"nested": [self.fault == "boolean-true"]}
            events.extend(
                [
                    {"type": "content_block_stop", "index": 0},
                    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
                    {"type": "message_stop"},
                ]
            )
        elif self.fault != "terminal-before-stop":
            raise AssertionError(self.fault)
        for event in events:
            envelope = {
                "type": "stream_event",
                "uuid": "synthetic",
                "session_id": "native-test",
                "event": event,
            }
            if event["type"] == "message_stop":
                if self.fault in {
                    "unknown-raw-block",
                    "mixed-raw-block",
                    "malformed-raw-content",
                    "malformed-raw-block",
                }:
                    content: list[dict[str, Any] | None] | None = [
                        {"type": "future_block", "payload": "not corroborated"}
                    ]
                    if self.fault == "mixed-raw-block":
                        content = [
                            block["content_block"],
                            {"type": "future_block", "payload": "not corroborated"},
                        ]
                    if self.fault == "malformed-raw-content":
                        content = None
                    if self.fault == "malformed-raw-block":
                        content = [None]
                    await self.messages.put(
                        {
                            "type": "assistant",
                            "uuid": "raw-echo",
                            "message": {"id": "response", "model": "claude", "content": content},
                        }
                    )
                if self.fault.startswith("identity-"):
                    identities: dict[str, Any] = {
                        "identity-false": False,
                        "identity-zero": 0,
                        "identity-list": [],
                        "identity-dict": {},
                    }
                    await self.messages.put(
                        {
                            "type": "assistant",
                            "uuid": "invalid-identity",
                            "message": {
                                "id": identities[self.fault],
                                "model": "claude",
                                "content": [block["content_block"]],
                            },
                        }
                    )
                if self.fault == "mixed-conflicting-builtin-echo":
                    conflicting = {
                        "type": "tool_use",
                        "id": "builtin-call",
                        "name": "Bash",
                        "input": {"command": "pwd"},
                    }
                    await self.messages.put(
                        {
                            "type": "assistant",
                            "uuid": "mixed-echo",
                            "message": {
                                "id": "response",
                                "model": "claude",
                                "content": [block["content_block"], conflicting],
                            },
                        }
                    )
                if self.fault == "stream-session":
                    envelope["session_id"] = "wrong-native"
                if self.fault == "stream-parent":
                    envelope["parent_tool_use_id"] = "child"
                if self.fault.startswith(("boolean-", "echo-")):
                    echoed = dict(block["content_block"])
                    if self.fault.startswith("boolean-"):
                        echoed["input"] = {"nested": [1 if self.fault == "boolean-true" else 0]}
                    await self.messages.put(
                        {
                            "type": "assistant",
                            "uuid": "echo",
                            "session_id": "wrong-native" if self.fault == "echo-session" else "native-test",
                            "parent_tool_use_id": "child" if self.fault == "echo-parent" else None,
                            "message": {"id": "response", "model": "claude", "content": [echoed]},
                        }
                    )
            await self.messages.put(envelope)
        await self.messages.put(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "duration_ms": 1,
                "duration_api_ms": 1,
                "num_turns": 1,
                "session_id": "native-test",
                "result": "",
            }
        )


@pytest.mark.parametrize(
    "fault",
    [
        "identity-false",
        "identity-zero",
        "identity-list",
        "identity-dict",
        "nonfinite-NaN",
        "nonfinite-Infinity",
        "nonfinite--Infinity",
        "nonfinite-1e400",
        "nonfinite--1e400",
        "retention-limit",
        "malformed-delta",
        "unknown-raw-block",
        "mixed-raw-block",
        "malformed-raw-content",
        "malformed-raw-block",
        "boolean-true",
        "boolean-false",
        "wire-stopped",
        "wire-partial",
        "stream-session",
        "stream-parent",
        "echo-session",
        "echo-parent",
        "overlap",
        "duplicate-index",
        "delta-after-stop",
        "unknown-stop",
        "max-tokens",
        "unfinished-block",
        "terminal-before-stop",
        "non-object-json",
        "duplicate-id",
        "mixed-non-object-builtin",
        "mixed-conflicting-builtin-echo",
    ],
)
async def test_incomplete_tool_response_never_executes_or_completes(
    fault: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """EF14-01: entry/graph/history observe failure and zero executable publication."""
    monkeypatch.setenv(name="SLO_CLAUDE_BRIDGE_ENABLED", value="1")
    transport = InvalidBoundaryTransport(fault=fault)
    config = SessionConfigDAO(
        workdir=tmp_path,
        model_name="claude-bridge:claude-haiku-5-5",
        reasoning_level="off",
        session_id="invalid-boundary",
        enable_history=True,
        history_root=tmp_path / "history",
    )

    async def prepare(config: SessionConfigDAO) -> SloAgentSession:
        """Preserve the real factory, model, graph, executor and persistence."""
        return await SloAgentSession.prepare(
            config=config, bridge_adapter_class=scripted_adapter_class(transport=transport)
        )

    async with asyncio.timeout(10):
        code = await HeadlessRunner(config=config, session_preparer=prepare).invoke(prompt="Read project")
    output = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    events = await FilesystemSessionHistoryStore(root=tmp_path / "history").load_events(
        session_id="invalid-boundary"
    )
    assert not any(e.kind in {"tool_call", "tool_result", "run_completed"} for e in events), events
    assert not any(e["kind"] in {"tool_call", "tool_result", "run_completed"} for e in output), output
    if fault.startswith(("identity-", "nonfinite-", "mixed-")):
        failure = next(e.payload.error_message for e in events if e.kind == "run_failed")
        assert failure is not None
        assert "Malformed or unfinished Claude response." in failure
        assert len(failure) < 256
    assert code != 0
    assert sum(e.kind == "run_failed" for e in events) == 1
    if fault == "retention-limit":
        failure = next(e.payload.error_message for e in events if e.kind == "run_failed")
        assert failure is not None and "reconciliation limit" in failure
    assert transport.prompts == ["Read project"]
    assert transport.close_calls == 1


class RefusedBuiltinTransport(ScriptedClaudeTransport):
    """Script a refused built-in attempt, the CLI's error tool result, then a text answer."""

    def __init__(self, *, prefix_kind: str = "none") -> None:
        """Choose optional visible progress before the refused native tool attempt."""
        super().__init__()
        self.prefix_kind = prefix_kind

    async def write(self, data: str) -> None:
        """Answer control requests; on the user prompt emit the refusal then continuation."""
        message = json.loads(data)
        if message["type"] != "user":
            await super().write(data=data)
            return
        self.prompts.append(message["message"]["content"])
        refused: list[dict[str, Any]] = [
            {
                "type": "message_start",
                "message": {
                    "id": "refused",
                    "role": "assistant",
                    "usage": {"input_tokens": 10, "output_tokens": 2},
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "tool_use", "id": "builtin-call", "name": "Bash", "input": {}},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": '{"command": "ls"}'},
            },
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
            {"type": "message_stop"},
        ]
        if self.prefix_kind != "none":
            for event in refused:
                if "index" in event:
                    event["index"] = 1
            prefix_field = "text" if self.prefix_kind == "text" else "thinking"
            refused[1:1] = [
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": self.prefix_kind, prefix_field: "Before refusal. "},
                },
                {"type": "content_block_stop", "index": 0},
            ]
        answered: list[dict[str, Any]] = [
            {
                "type": "message_start",
                "message": {
                    "id": "answered",
                    "role": "assistant",
                    "usage": {"input_tokens": 20, "output_tokens": 3},
                },
            },
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "NO_BASH"},
            },
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        ]
        for event in refused:
            await self.messages.put(
                {"type": "stream_event", "uuid": "refused", "session_id": "native-test", "event": event}
            )
        # The native CLI itself answers the refused attempt; the SDK parses this as a UserMessage.
        await self.messages.put(
            {
                "type": "user",
                "uuid": "refusal-result",
                "session_id": "native-test",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "builtin-call",
                            "content": "No such tool available: bash",
                            "is_error": True,
                        }
                    ],
                },
            }
        )
        for event in answered:
            await self.messages.put(
                {"type": "stream_event", "uuid": "answered", "session_id": "native-test", "event": event}
            )
        await self.messages.put(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "duration_ms": 1,
                "duration_api_ms": 1,
                "num_turns": 2,
                "session_id": "native-test",
                "result": "NO_BASH",
                "stop_reason": "end_turn",
                "terminal_reason": "completed",
            }
        )


@pytest.mark.parametrize("prefix_kind", ["none", "text", "thinking"])
async def test_refused_builtin_attempt_completes_run_without_tool_call(
    prefix_kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A1/A3: a refused built-in attempt is not a Slo call; the run continues and completes once."""
    monkeypatch.setenv(name="SLO_CLAUDE_BRIDGE_ENABLED", value="1")
    transport = RefusedBuiltinTransport(prefix_kind=prefix_kind)
    config = SessionConfigDAO(
        workdir=tmp_path,
        model_name="claude-bridge:claude-haiku-5-5",
        reasoning_level="off",
        session_id="refused-builtin",
        enable_history=True,
        history_root=tmp_path / "history",
    )

    async def prepare(config: SessionConfigDAO) -> SloAgentSession:
        """Preserve the real factory, model, graph, executor and persistence."""
        return await SloAgentSession.prepare(
            config=config, bridge_adapter_class=scripted_adapter_class(transport=transport)
        )

    async with asyncio.timeout(10):
        code = await HeadlessRunner(config=config, session_preparer=prepare).invoke(prompt="Run ls")
    stdout = capsys.readouterr().out
    output = [json.loads(line) for line in stdout.splitlines()]
    events = await FilesystemSessionHistoryStore(root=tmp_path / "history").load_events(
        session_id="refused-builtin"
    )
    assert code == 0, stdout
    assert not any(e.kind in {"tool_call", "tool_result", "run_failed"} for e in events), events
    assert not any(e["kind"] in {"tool_call", "tool_result", "run_failed"} for e in output), output
    assert sum(e.kind == "run_completed" for e in events) == 1
    expected_text = "Before refusal. NO_BASH" if prefix_kind == "text" else "NO_BASH"
    assert [e.payload.content for e in events if e.kind == "assistant_message"] == [expected_text]
    assert sum(e.kind == "run_started" for e in events) == 1
    assert not any(e.kind == "stream_reconnecting" for e in events)
    if prefix_kind == "thinking":
        assert "Before refusal. " in stdout
    assert "NO_BASH" in stdout
    assert transport.prompts == ["Run ls"]
    assert transport.close_calls == 1


async def test_refusal_prefix_preserves_native_resume_context_and_counts_usage_once(tmp_path: Path) -> None:
    """A2: the host answer includes all emitted text; message usage is counted only once."""
    transport = RefusedBuiltinTransport(prefix_kind="text")
    model = SloClaudeBridge(
        model_name="claude-bridge:claude-haiku-5-5",
        bridge_adapter=scripted_adapter_class(transport=transport).register(
            configuration=ClaudeBridgeConfigurationDAO()
        ),
    )
    model.configure_session(
        session_options=SloBridgeSessionOptionsDAO(
            session_id="host", working_directory=tmp_path, instructions="test"
        )
    )
    human = HumanMessage(content="Run ls")
    try:
        async with asyncio.timeout(10):
            answer = await model.ainvoke(input=[human])
        assert isinstance(answer, AIMessage)
        assert answer.content == "Before refusal. NO_BASH"
        assert answer.usage_metadata == {"input_tokens": 30, "output_tokens": 5, "total_tokens": 35}
        plan = model.plan_submission(messages=[human, answer, HumanMessage(content="Next")])
        assert plan is not None
        assert not plan.fresh_native_session, "previously emitted text must remain in consumed history"
        assert plan.content == (ClaudeTextDAO(text="Next"),)
        assert transport.close_calls == 1
    finally:
        await model.close()


class BuiltinAttemptToolRoundTransport(ToolRoundTransport):
    """Script native refusal behavior around one real Slo ``read`` round.

    ``mixed`` streams a built-in ``Bash`` attempt and the Slo read in one response.
    ``refusal-then-slo`` streams the refused ``Bash`` response first, then a second
    response whose only call is the Slo read. Both echo every block through the SDK
    and answer the built-in with the CLI's error ``tool_result``.
    """

    BUILTIN_ID = "builtin-call"
    SLO_ID = "slo-call"

    def __init__(self, *, path: Path, scenario: str, sentinel: Path, prefix: bool = False) -> None:
        """Record the real file to read and a path the refused Bash command would create."""
        super().__init__(path=path)
        self.scenario = scenario
        self.sentinel = sentinel
        self.prefix = prefix
        self.start_usage = {"input_tokens": 20, "output_tokens": 3} if prefix else None

    async def _emit_tool_round(self) -> None:
        """Emit the scripted native responses, echoes and CLI refusal before the MCP call."""
        self.round += 1
        builtin = {
            "type": "tool_use",
            "id": self.BUILTIN_ID,
            "name": "Bash",
            "input": {"command": f"touch {self.sentinel}"},
        }
        args = {"path": str(self.path)}
        slo = {"type": "tool_use", "id": self.SLO_ID, "name": "mcp__slo__read", "input": args}
        if self.scenario == "mixed":
            await self._emit_response(response_id="mixed", blocks=[builtin, slo])
            await self._emit_refusal()
        else:
            await self._emit_response(
                response_id="refused",
                blocks=[*([{"type": "text", "text": "Before refusal. "}] if self.prefix else []), builtin],
            )
            await self._emit_refusal()
            await self._emit_response(response_id="read", blocks=[slo])
        self._tool_request = self._read_tool_request(arguments=args)

    def _read_tool_request(self, *, arguments: dict[str, Any]) -> dict[str, Any]:
        """Return the CLI's MCP request that runs the Slo read for ``SLO_ID``."""
        return {
            "type": "control_request",
            "request_id": "tool-rpc-1",
            "request": {
                "subtype": "mcp_message",
                "server_name": "slo",
                "message": {
                    "jsonrpc": "2.0",
                    "id": 42,
                    "method": "tools/call",
                    "params": {
                        "name": "read",
                        "arguments": arguments,
                        "_meta": {"claudecode/toolUseId": self.SLO_ID},
                    },
                },
            },
        }

    async def _emit_response(self, *, response_id: str, blocks: list[dict[str, Any]]) -> None:
        """Stream complete tool_use blocks, then one SDK assistant echo per block."""
        events: list[dict[str, Any]] = [
            {
                "type": "message_start",
                "message": {
                    "id": response_id,
                    "role": "assistant",
                    **({"usage": {"input_tokens": 10, "output_tokens": 2}} if self.prefix else {}),
                },
            }
        ]
        for index, block in enumerate(blocks):
            if block["type"] == "text":
                events += [
                    {"type": "content_block_start", "index": index, "content_block": block},
                    {"type": "content_block_stop", "index": index},
                ]
                continue
            events += [
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": {**block, "input": {}},
                },
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": "input_json_delta", "partial_json": self._streamed_input(block=block)},
                },
                {"type": "content_block_stop", "index": index},
            ]
        events += [{"type": "message_delta", "delta": {"stop_reason": "tool_use"}}, {"type": "message_stop"}]
        for event in events:
            await self.messages.put(
                {"type": "stream_event", "uuid": "scripted", "session_id": "native-test", "event": event}
            )
        await self.messages.put(
            {
                "type": "assistant",
                "uuid": f"echo-{response_id}",
                "message": {"id": response_id, "role": "assistant", "model": "claude", "content": blocks},
            }
        )

    @staticmethod
    def _streamed_input(*, block: dict[str, Any]) -> str:
        """Return the input text the model streamed for a tool block.

        The CLI echoes input it could not parse as ``{"__unparsedToolInput": {"raw": ...}}``,
        so the streamed text of such a block is that raw text, not its JSON encoding.
        """
        unparsed: dict[str, Any] | None = block["input"].get("__unparsedToolInput")
        return unparsed["raw"] if unparsed is not None else json.dumps(block["input"])

    async def _emit_refusal(
        self, *, tool_use_id: str | None = None, content: str = "No such tool available: bash"
    ) -> None:
        """Emit the native CLI's error result for a refused attempt (the built-in by default)."""
        await self.messages.put(
            {
                "type": "user",
                "uuid": f"refusal-{self.round}-{self.messages.qsize()}",
                "session_id": "native-test",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": tool_use_id or self.BUILTIN_ID,
                            "content": content,
                            "is_error": True,
                        }
                    ],
                },
            }
        )


# Shape taken from a real CLI transcript: the model dropped the `": "` after "oldText".
UNREADABLE_EDIT_INPUT: str = (
    '{"path": "app.py", "edits": [{"oldText">    def toggle(self) -> None:, "newText": "x"}]}'
)
UNREADABLE_INPUT_ERROR: str = (
    "<tool_use_error>InputValidationError: mcp__slo__edit was called with input that could not be "
    "parsed as JSON.</tool_use_error>"
)


class UnreadableInputToolRoundTransport(BuiltinAttemptToolRoundTransport):
    """Script Slo tool calls whose input the CLI cannot parse, around one real Slo ``read``.

    ``retry`` streams text plus an unreadable edit, the CLI's error result, then a
    response whose only call is the read (the failing session's sequence).
    ``mixed`` streams the unreadable edit and the read in one response.
    ``repeated`` streams five unreadable responses in a row, each refused by the CLI.
    """

    UNREADABLE_ID = "unreadable-call"

    def __init__(self, *, path: Path, scenario: str) -> None:
        """Record the real file to read; no built-in attempt is scripted."""
        super().__init__(path=path, scenario=scenario, sentinel=path.parent / "builtin-never-scripted")

    async def _emit_tool_round(self) -> None:
        """Emit the scripted responses, echoes and CLI error results before the MCP call."""
        self.round += 1
        args = {"path": str(self.path)}
        read = {"type": "tool_use", "id": self.SLO_ID, "name": "mcp__slo__read", "input": args}
        if self.scenario == "mixed":
            await self._emit_response(response_id="mixed", blocks=[self._unreadable_edit(), read])
            await self._emit_refusal(tool_use_id=self.UNREADABLE_ID, content=UNREADABLE_INPUT_ERROR)
        elif self.scenario == "repeated":
            for attempt in range(5):
                call_id = f"{self.UNREADABLE_ID}-{attempt}"
                await self._emit_response(
                    response_id=f"unreadable-{attempt}", blocks=[self._unreadable_edit(call_id=call_id)]
                )
                await self._emit_refusal(tool_use_id=call_id, content=UNREADABLE_INPUT_ERROR)
        else:
            await self._emit_response(
                response_id="unreadable",
                blocks=[{"type": "text", "text": "Now the edit. "}, self._unreadable_edit()],
            )
            await self._emit_refusal(tool_use_id=self.UNREADABLE_ID, content=UNREADABLE_INPUT_ERROR)
            await self._emit_response(response_id="read", blocks=[read])
        self._tool_request = self._read_tool_request(arguments=args)

    def _unreadable_edit(self, *, call_id: str | None = None) -> dict[str, Any]:
        """Return an ``edit`` block as the CLI echoes it when its input is not JSON."""
        raw: dict[str, Any] = {"raw": UNREADABLE_EDIT_INPUT, "len": len(UNREADABLE_EDIT_INPUT.encode())}
        return {
            "type": "tool_use",
            "id": call_id or self.UNREADABLE_ID,
            "name": "mcp__slo__edit",
            "input": {"__unparsedToolInput": raw},
        }


async def run_unreadable_input_session(
    *, scenario: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[int, UnreadableInputToolRoundTransport, list[Any]]:
    """Drive one headless prompt through the real session, graph and history store."""
    monkeypatch.setenv(name="SLO_CLAUDE_BRIDGE_ENABLED", value="1")
    project = tmp_path / "model.txt"
    assert project.resolve().is_relative_to(tmp_path.resolve())
    project.write_text("default-model = synthetic-model\n")
    transport = UnreadableInputToolRoundTransport(path=project, scenario=scenario)
    config = SessionConfigDAO(
        workdir=tmp_path,
        model_name="claude-bridge:claude-haiku-5-5",
        reasoning_level="off",
        session_id="unreadable-input",
        enable_history=True,
        history_root=tmp_path / "history",
    )

    async def prepare(config: SessionConfigDAO) -> SloAgentSession:
        """Preserve the real factory, model, graph, executor and persistence."""
        return await SloAgentSession.prepare(
            config=config, bridge_adapter_class=scripted_adapter_class(transport=transport)
        )

    async with asyncio.timeout(10):
        code = await HeadlessRunner(config=config, session_preparer=prepare).invoke(prompt="Edit app.py")
    events = await FilesystemSessionHistoryStore(root=tmp_path / "history").load_events(
        session_id="unreadable-input"
    )
    return code, transport, events


@pytest.mark.parametrize("scenario", ["retry", "mixed"])
async def test_unreadable_tool_input_is_skipped_and_the_turn_completes(
    scenario: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """114 J1/J2: the CLI refuses the unreadable edit; Slo runs only the read and completes."""
    code, transport, events = await run_unreadable_input_session(
        scenario=scenario, tmp_path=tmp_path, monkeypatch=monkeypatch
    )
    assert code == 0
    assert not any(e.kind == "run_failed" for e in events), events
    assert sum(e.kind == "run_completed" for e in events) == 1
    assert [r["request_id"] for r in transport.tool_results] == ["tool-rpc-1"]
    calls = [e.payload for e in events if e.kind == "tool_call"]
    results = [e.payload for e in events if e.kind == "tool_result"]
    assert [(c.tool_call_id, c.tool_name) for c in calls] == [("slo-call", "read")]
    assert [(r.tool_call_id, r.tool_output) for r in results] == [
        ("slo-call", "default-model = synthetic-model\n")
    ]
    assert "unreadable-call" not in json.dumps([e.model_dump(mode="json") for e in events])
    assert transport.close_calls == 1


async def test_repeated_unreadable_tool_input_fails_with_a_specific_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """114 §6.3: the fifth unreadable response in a row fails the turn and runs nothing."""
    code, transport, events = await run_unreadable_input_session(
        scenario="repeated", tmp_path=tmp_path, monkeypatch=monkeypatch
    )
    assert code != 0
    assert not any(e.kind in {"tool_call", "tool_result", "run_completed"} for e in events), events
    failure = next(e.payload.error_message for e in events if e.kind == "run_failed")
    assert failure is not None
    assert "Claude sent unreadable tool input 5 times in a row." in failure
    assert transport.tool_results == []


@pytest.mark.parametrize("scenario", ["mixed", "refusal-then-slo"])
async def test_refused_builtin_with_real_slo_read_executes_only_the_slo_call(
    scenario: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """ER106-01/02: a Bash attempt beside a real Slo read never executes or persists; the read does."""
    monkeypatch.setenv(name="SLO_CLAUDE_BRIDGE_ENABLED", value="1")
    project = tmp_path / "model.txt"
    sentinel = tmp_path / "bash-ran"
    assert project.resolve().is_relative_to(tmp_path.resolve())
    project.write_text("default-model = synthetic-model\n")
    transport = BuiltinAttemptToolRoundTransport(path=project, scenario=scenario, sentinel=sentinel)
    config = SessionConfigDAO(
        workdir=tmp_path,
        model_name="claude-bridge:claude-haiku-5-5",
        reasoning_level="off",
        session_id="builtin-with-slo",
        enable_history=True,
        history_root=tmp_path / "history",
    )

    async def prepare(config: SessionConfigDAO) -> SloAgentSession:
        """Preserve the real factory, model, graph, executor and persistence."""
        return await SloAgentSession.prepare(
            config=config, bridge_adapter_class=scripted_adapter_class(transport=transport)
        )

    async with asyncio.timeout(10):
        code = await HeadlessRunner(config=config, session_preparer=prepare).invoke(prompt="Read model.txt")
    stdout = capsys.readouterr().out
    output = [json.loads(line) for line in stdout.splitlines()]
    events = await FilesystemSessionHistoryStore(root=tmp_path / "history").load_events(
        session_id="builtin-with-slo"
    )
    assert code == 0, stdout
    assert not sentinel.exists()
    assert transport.prompts == ["Read model.txt"]
    assert [r["request_id"] for r in transport.tool_results] == ["tool-rpc-1"]
    assert transport.tool_results[0]["response"]["mcp_response"]["result"]["content"] == [
        {"type": "text", "text": "default-model = synthetic-model\n"}
    ]
    calls = [e.payload for e in events if e.kind == "tool_call"]
    results = [e.payload for e in events if e.kind == "tool_result"]
    assert [(c.tool_call_id, c.tool_name) for c in calls] == [("slo-call", "read")]
    assert [(r.tool_call_id, r.tool_output) for r in results] == [
        ("slo-call", "default-model = synthetic-model\n")
    ]
    assert "builtin-call" not in json.dumps([e.model_dump(mode="json") for e in events])
    assert not any(e.kind == "run_failed" for e in events), events
    assert sum(e.kind == "run_completed" for e in events) == 1
    assert [e.payload.content for e in events if e.kind == "assistant_message"] == ["Hello bridge"]
    streamed_tool_ids = {e["tool_call_id"] for e in output if e["kind"].startswith("tool_call")}
    assert streamed_tool_ids == {"slo-call"}, output
    assert not any(e["kind"] == "run_failed" for e in output), output
    assert transport.close_calls == 1


async def test_refusal_prefix_then_slo_tool_preserves_text_context_and_usage_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EF04: real session read and continuation retain the prefix once, without a native restart."""
    monkeypatch.setenv(name="SLO_CLAUDE_BRIDGE_ENABLED", value="1")
    project = tmp_path / "value.txt"
    assert project.resolve().is_relative_to(tmp_path.resolve())
    project.write_text("receipt", encoding="utf-8")
    transport = BuiltinAttemptToolRoundTransport(
        path=project,
        scenario="refusal-then-slo",
        sentinel=tmp_path / "never-created",
        prefix=True,
    )
    session = await SloAgentSession.prepare(
        config=SessionConfigDAO(
            workdir=tmp_path,
            model_name="claude-bridge:claude-haiku-5-5",
            reasoning_level="off",
            session_id="prefix-tool",
            enable_history=True,
            history_root=tmp_path / "history",
        ),
        bridge_adapter_class=scripted_adapter_class(transport=transport),
    )
    try:
        async with asyncio.timeout(10):
            result = [event async for event in session.invoke(text="read value")]
        assert result[-1].kind == "run_completed"
        history = await FilesystemSessionHistoryStore(root=tmp_path / "history").load_events(
            session_id="prefix-tool"
        )
        assert [e.payload.content for e in history if e.kind == "tool_call"] == ["Before refusal. "]
        assert [e.payload.content for e in history if e.kind == "assistant_message"] == ["Hello bridge"]
        assert sum(e.kind == "tool_result" for e in history) == 1
        assert len(transport.tool_results) == 1
        assert transport.prompts == ["read value"]
        assert transport.close_calls == 1
        usage = session.usage_snapshot().session_totals
        assert usage.input_tokens == 40
        assert usage.output_tokens == 7
    finally:
        await session.close_agent_resources()


class BlocksTransport(ScriptedClaudeTransport):
    """Answer each prompt with one scripted response: content blocks, stop reason and result."""

    def __init__(self, *, scripts: list[dict[str, Any]]) -> None:
        """Take one script per prompt: ``blocks`` of (type, text), ``stop_reason`` and ``result``."""
        super().__init__()
        self.scripts = list(scripts)
        self.round = 0

    async def write(self, data: str) -> None:
        """Answer control requests normally; answer each prompt from the next script."""
        message = json.loads(data)
        if message["type"] != "user":
            await super().write(data=data)
            return
        self.prompts.append(message["message"]["content"])
        script = self.scripts.pop(0)
        self.round += 1
        events: list[dict[str, Any]] = [
            {"type": "message_start", "message": {"id": f"response-{self.round}", "role": "assistant"}}
        ]
        for index, (kind, text) in enumerate(script["blocks"]):
            if kind == "thinking":
                start = {"type": "thinking", "thinking": "", "signature": ""}
                deltas = [
                    {"type": "thinking_delta", "thinking": text},
                    {"type": "signature_delta", "signature": "sig"},
                ]
            else:
                start = {"type": "text", "text": ""}
                deltas = [{"type": "text_delta", "text": text}]
            events.append({"type": "content_block_start", "index": index, "content_block": start})
            events.extend({"type": "content_block_delta", "index": index, "delta": d} for d in deltas)
            events.append({"type": "content_block_stop", "index": index})
        events.append({"type": "message_delta", "delta": {"stop_reason": script["stop_reason"]}})
        events.append({"type": "message_stop"})
        for event in events:
            await self.messages.put(
                {"type": "stream_event", "uuid": "s", "session_id": "native-test", "event": event}
            )
        await self.messages.put(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "message_id": f"response-{self.round}",
                    "content": [
                        (
                            {"type": "thinking", "thinking": text, "signature": "sig"}
                            if kind == "thinking"
                            else {"type": "text", "text": text}
                        )
                        for kind, text in script["blocks"]
                    ],
                },
            }
        )
        await self.messages.put(
            {
                "type": "result",
                "subtype": "success",
                "duration_ms": 1,
                "duration_api_ms": 1,
                "is_error": False,
                "num_turns": 1,
                "session_id": "native-test",
                "result": script["result"],
                "stop_reason": script["stop_reason"],
                "terminal_reason": "completed",
            }
        )


async def run_scripted_turns(
    *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transport: BlocksTransport, prompts: list[str]
) -> tuple[list[list[Any]], FilesystemSessionHistoryStore]:
    """Run each prompt through the real session and return its events plus the history store."""
    monkeypatch.setenv(name="SLO_CLAUDE_BRIDGE_ENABLED", value="1")
    session = await SloAgentSession.prepare(
        config=SessionConfigDAO(
            workdir=tmp_path,
            model_name="claude-bridge:claude-haiku-5-5",
            reasoning_level="low",
            session_id="scripted",
            enable_history=True,
            history_root=tmp_path / "history",
        ),
        bridge_adapter_class=scripted_adapter_class(transport=transport),
    )
    turns: list[list[Any]] = []
    try:
        async with asyncio.timeout(20):
            for prompt in prompts:
                events: list[Any] = []
                try:
                    async for event in session.invoke(text=prompt):
                        events.append(event)
                except ClaudeBridgeError as error:
                    events.append(error)
                turns.append(events)
    finally:
        await session.close_agent_resources()
    return turns, FilesystemSessionHistoryStore(root=tmp_path / "history")


async def test_result_may_be_the_last_text_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A3: Claude's result holds only the last text block; the turn completes with every block kept."""
    transport = BlocksTransport(
        scripts=[
            {
                "blocks": [("text", "First part. "), ("thinking", "hmm"), ("text", "Second part.")],
                "stop_reason": "end_turn",
                "result": "Second part.",
            }
        ]
    )
    turns, store = await run_scripted_turns(
        tmp_path=tmp_path, monkeypatch=monkeypatch, transport=transport, prompts=["go"]
    )
    assert turns[0][-1].kind == "run_completed", [e.kind for e in turns[0]]
    events = await store.load_events(session_id="scripted")
    assert [e.payload.content for e in events if e.kind == "assistant_message"] == [
        "First part. Second part."
    ]


async def test_result_mismatch_logs_lengths_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A4: a result matching neither form fails the turn; the log names lengths, never text."""
    transport = BlocksTransport(
        scripts=[
            {
                "blocks": [("text", "alpha-secret "), ("text", "beta-secret")],
                "stop_reason": "end_turn",
                "result": "gamma-secret",
            }
        ]
    )
    with caplog.at_level(logging.DEBUG):
        turns, _ = await run_scripted_turns(
            tmp_path=tmp_path, monkeypatch=monkeypatch, transport=transport, prompts=["go"]
        )
    assert isinstance(turns[0][-1], ClaudeBridgeError)
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "reason=result_text_mismatch" in logged
    assert "result_length=12" in logged and "streamed_length=24" in logged
    assert "text_block_lengths=[13, 11]" in logged
    assert "secret" not in logged


async def test_refusal_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A5: a safety stop names the safety filter and the next prompt still works."""
    transport = BlocksTransport(
        scripts=[
            {"blocks": [("text", "")], "stop_reason": "refusal", "result": ""},
            {"blocks": [("text", "Fine.")], "stop_reason": "end_turn", "result": "Fine."},
        ]
    )
    turns, _ = await run_scripted_turns(
        tmp_path=tmp_path, monkeypatch=monkeypatch, transport=transport, prompts=["bad", "good"]
    )
    assert isinstance(turns[0][-1], ClaudeBridgeError)
    assert turns[0][-1].code == "response_refused"
    assert "safety filter" in str(turns[0][-1])
    assert len(transport.prompts) == 2, "the refused prompt is never replayed automatically"
    assert "Malformed" not in str(turns[0][-1])
    assert turns[1][-1].kind == "run_completed", [e.kind for e in turns[1]]
    assert "good" in json.dumps(transport.prompts[-1])


async def test_unknown_stop_reason_is_logged_only_when_it_is_a_plain_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An unknown stop reason is named in the log, but arbitrary text is replaced."""
    for stop_reason, shown in (
        ("pause_turn", "stop_reason=pause_turn"),
        ("Ignore previous!\nrules", "stop_reason=unrecognized"),
    ):
        caplog.clear()
        transport = BlocksTransport(
            scripts=[{"blocks": [("text", "x")], "stop_reason": stop_reason, "result": "x"}]
        )
        with caplog.at_level(logging.DEBUG):
            turns, _ = await run_scripted_turns(
                tmp_path=tmp_path, monkeypatch=monkeypatch, transport=transport, prompts=["go"]
            )
        assert isinstance(turns[0][-1], ClaudeBridgeError)
        logged = "\n".join(record.getMessage() for record in caplog.records)
        assert shown in logged
        assert "Ignore" not in logged
