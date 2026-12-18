"""Per-response native stream validation, before executable publication."""

import json
import re
from dataclasses import asdict

from claude_agent_sdk import AssistantMessage, TextBlock, ThinkingBlock, ToolUseBlock

# Native JSON payloads and SDK dataclass serialization are heterogeneous at this boundary.
from typing import Any, ClassVar, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from config.logger import log_warning
from .cli_input_rewrite import ClaudeCliInputRewrite
from .dao import ClaudeToolCallDAO, ClaudeUsageDAO
from .exceptions import ClaudeBridgeError

# Names the CLI routes to Slo-owned MCP tools; any other tool_use is a built-in attempt.
SLO_TOOL_PREFIX: str = "mcp__slo__"
# Key under which the CLI echoes tool input it could not parse: {"raw": <text>, "len": <bytes>}.
UNPARSED_TOOL_INPUT_KEY: str = "__unparsedToolInput"
# Stop reasons that end a response without tool calls normally.
_TEXT_STOP_REASONS: frozenset[str] = frozenset({"end_turn", "stop_sequence", "max_tokens"})
# A stop reason is logged only when it is a short snake_case identifier.
_STOP_REASON_NAME: re.Pattern[str] = re.compile(r"[a-z][a-z0-9_]{0,31}")


class NativeFragment(NamedTuple):
    """New answer text, new thinking text for one native block, and boundary status."""

    text: str
    boundary: bool
    thinking: str = ""
    thinking_index: int = 0


class NativeBlock(BaseModel):
    """Validated native block with bounded incremental input and completion state."""

    model_config = ConfigDict(extra="ignore")
    type: str
    id: str = ""
    name: str = ""
    input: dict[str, Any] = Field(default_factory=dict)
    text: str = ""
    thinking: str = ""
    signature: str = ""
    partial_json: str = ""
    stopped: bool = False

    def append(self, *, delta: dict[str, Any]) -> str:
        """Accept only deltas belonging to this still-open block."""
        if self.stopped or not isinstance(delta, dict):
            raise ClaudeBridgeError.protocol_error(reason="block_closed_or_delta_not_object")
        kind = delta.get("type")
        if self.type == "tool_use" and kind == "input_json_delta":
            fragment = delta.get("partial_json")
            if not isinstance(fragment, str):
                raise ClaudeBridgeError.protocol_error(reason="tool_delta_fragment_not_string")
            if len(self.partial_json.encode()) + len(fragment.encode()) > 1024 * 1024:
                raise ClaudeBridgeError(
                    code="buffer_limit_exceeded", safe_message="Claude tool input exceeded its limit."
                )
            self.partial_json += fragment
            return ""
        if self.type == "text" and kind == "text_delta":
            fragment = delta.get("text")
            if not isinstance(fragment, str):
                raise ClaudeBridgeError.protocol_error(reason="text_delta_fragment_not_string")
            self.text += fragment
            return fragment
        if self.type == "thinking" and kind in {"thinking_delta", "signature_delta"}:
            field = "thinking" if kind == "thinking_delta" else "signature"
            fragment = delta.get(field)
            if not isinstance(fragment, str):
                raise ClaudeBridgeError.protocol_error(reason="thinking_delta_fragment_not_string")
            setattr(self, field, getattr(self, field) + fragment)
            return ""
        raise ClaudeBridgeError.protocol_error(reason="block_delta_unsupported")

    def is_slo_tool(self) -> bool:
        """Return True when this block is a tool_use addressed to a Slo-owned MCP tool.

        Any other tool_use is a built-in attempt that the native CLI itself refuses.
        """
        return self.type == "tool_use" and self.name.startswith(SLO_TOOL_PREFIX)

    def has_unreadable_input(self) -> bool:
        """Return True when this tool_use's streamed input is not parseable JSON.

        The native CLI refuses such a call before any MCP dispatch and answers the
        model with an error result, so it is a refused attempt, not a broken stream.
        Readable JSON that breaks other argument rules, or an invalid native ID, is
        not a refusal: ``validated_arguments`` still rejects those as protocol failures.
        """
        if self.type != "tool_use" or not self.partial_json or not 1 <= len(self.id) <= 256:
            return False
        try:
            json.loads(self.partial_json)
        except json.JSONDecodeError:
            return True
        except RecursionError:
            return False
        return False

    def is_echo_of_unreadable_call(self, *, echoed: "NativeBlock") -> bool:
        """Return True when ``echoed`` is the CLI's echo of this unreadable call.

        The CLI echoes the exact streamed text under ``UNPARSED_TOOL_INPUT_KEY``;
        id, name and that raw text must all match.
        """
        unparsed: Any = echoed.input.get(UNPARSED_TOOL_INPUT_KEY)
        return (
            echoed.id == self.id
            and echoed.name == self.name
            and isinstance(unparsed, dict)
            and unparsed.get("raw") == self.partial_json
        )

    def validated_arguments(self) -> dict[str, Any]:
        """Return this tool_use's decoded arguments after the validation every native call needs.

        Built-in attempts and Slo tools share this check: it never repairs incomplete
        native JSON and it never depends on whether Slo will execute the call.

        Raises:
            ClaudeBridgeError: Not a tool_use, invalid ID length, malformed JSON,
                nonfinite numbers (including exponent overflow) or non-object arguments.
        """
        if self.type != "tool_use" or not 1 <= len(self.id) <= 256:
            raise ClaudeBridgeError.protocol_error(reason="tool_use_invalid_block")
        try:
            arguments = json.loads(self.partial_json) if self.partial_json else self.input
            # Delta strings bypass admission's JSON check; validate decoded values,
            # including exponent overflow, independently of optional assistant echoes.
            NativeResponseAssembly.json_identity(value=arguments)
        except (ValueError, RecursionError):
            raise ClaudeBridgeError.protocol_error(reason="tool_arguments_not_json") from None
        if not isinstance(arguments, dict):
            raise ClaudeBridgeError.protocol_error(reason="tool_arguments_not_object")
        return arguments

    def complete_call(self) -> ClaudeToolCallDAO:
        """Build the Slo call for a validated Slo tool; built-in attempts are never calls."""
        if not self.is_slo_tool():
            raise ClaudeBridgeError.protocol_error(reason="tool_call_not_slo_tool")
        arguments = self.validated_arguments()
        try:
            return ClaudeToolCallDAO(
                tool_call_id=self.id, name=self.name.removeprefix(SLO_TOOL_PREFIX), arguments=arguments
            )
        except ValidationError:
            raise ClaudeBridgeError.protocol_error(reason="tool_call_dao_invalid") from None


class NativeResponseAssembly:
    """Own native ordering and bounded response-scoped corroboration snapshots."""

    # Consecutive responses holding a refused unreadable call before the invocation fails.
    MAX_REJECTED_RESPONSES_IN_A_ROW: ClassVar[int] = 5

    def __init__(self, *, max_retained_bytes: int = 32 * 1024 * 1024) -> None:
        """Create an empty assembly, not an implicit response boundary."""
        self._max_retained_bytes = max_retained_bytes
        self._admitted_bytes = 0
        self._native_session_id: str | None = None
        self.response_id = "response"
        self.text = ""
        self.calls: tuple[ClaudeToolCallDAO, ...] = ()
        self._blocks: dict[int, NativeBlock] = {}
        self._open = False
        self._stop_reason: str | None = None
        self.usage = ClaudeUsageDAO()
        self._response_ids: set[str] = set()
        self._snapshots: dict[str, tuple[NativeBlock, ...]] = {}
        self._echoes: list[tuple[NativeBlock, ...]] = []
        self._fragment_ids: dict[str, tuple[str, str]] = {}
        # Reset by any completed response without a refused unreadable call.
        self._rejected_responses_in_a_row: int = 0

    def _admit(self, *, value: Any) -> None:
        """Bound invocation retention without evicting evidence needed for late echoes.

        Charge all input, including repeats, before retaining it. A conservative
        factor of four covers normalized snapshots, UUID keys, pending echoes
        and duplicated streamed text; fixed per-envelope charge bounds counts.
        This is a serialized-data budget, not an exact Python heap measurement.
        """
        cost = 256 + 4 * len(NativeResponseAssembly.json_identity(value=value).encode())
        if self._admitted_bytes + cost > self._max_retained_bytes:
            raise ClaudeBridgeError(
                code="buffer_limit_exceeded",
                safe_message="Claude reconciliation limit exceeded.",
            )
        self._admitted_bytes += cost

    def validate_scope(self, *, session_id: str | None, parent_tool_use_id: str | None) -> None:
        """Bind the first supplied native session and require root messages.

        Missing session metadata remains compatible with older SDK messages; it
        neither establishes nor clears the binding. Host session IDs are unrelated.
        Any supplied parent (including empty string) is not the native root.
        """
        if parent_tool_use_id is not None:
            raise ClaudeBridgeError.protocol_error(reason="scope_parent_tool_use_present")
        if session_id is None:
            return
        if not isinstance(session_id, str) or not 1 <= len(session_id) <= 256:
            raise ClaudeBridgeError.protocol_error(reason="scope_session_id_invalid")
        if self._native_session_id is not None and session_id != self._native_session_id:
            raise ClaudeBridgeError.protocol_error(reason="scope_session_id_changed")
        self._native_session_id = session_id

    def consume(self, *, event: dict[str, Any]) -> NativeFragment:
        """Return new text, new thinking and a validated boundary; never partial calls.

        Thinking is a separate field so it is never mistaken for answer text.
        """
        self._admit(value=event)
        kind = event.get("type")
        if kind == "ping":
            return NativeFragment(text="", boundary=False)
        if kind == "message_start":
            self._start(event=event)
            return NativeFragment(text="", boundary=False)
        if not self._open:
            raise ClaudeBridgeError.protocol_error(reason="event_outside_open_response")
        if kind == "message_delta":
            if self._stop_reason is not None:
                raise ClaudeBridgeError.protocol_error(reason="message_delta_repeated")
            delta = event.get("delta")
            if not isinstance(delta, dict) or not isinstance(delta.get("stop_reason"), str):
                raise ClaudeBridgeError.protocol_error(reason="message_delta_invalid")
            self._stop_reason = delta["stop_reason"]
            self.usage = self.usage.overwritten_by_native(payload=event.get("usage"))
            return NativeFragment(text="", boundary=False)
        if kind == "message_stop":
            self._complete()
            return NativeFragment(text="", boundary=True)
        index = event.get("index")
        if not isinstance(index, int) or index < 0:
            raise ClaudeBridgeError.protocol_error(reason="block_index_invalid")
        if kind == "content_block_start":
            self._start_block(index=index, event=event)
            started = self._blocks[index]
            fragment = started.text if started.type == "text" else ""
            self.text += fragment
            return NativeFragment(
                text=fragment,
                boundary=False,
                thinking=started.thinking if started.type == "thinking" else "",
                thinking_index=index,
            )
        block = self._blocks.get(index)
        if block is None or block.stopped:
            raise ClaudeBridgeError.protocol_error(reason="block_missing_or_stopped")
        if kind == "content_block_stop":
            block.stopped = True
            return NativeFragment(text="", boundary=False)
        if kind == "content_block_delta":
            thinking_before = block.thinking
            fragment = block.append(delta=event.get("delta", {}))
            thinking = block.thinking[len(thinking_before) :]
            self.text += fragment
            if len(self.text.encode()) > 8 * 1024 * 1024:
                raise ClaudeBridgeError(
                    code="buffer_limit_exceeded", safe_message="Claude response exceeded its limit."
                )
            return NativeFragment(text=fragment, boundary=False, thinking=thinking, thinking_index=index)
        raise ClaudeBridgeError.protocol_error(reason="event_type_unsupported")

    def _start(self, *, event: dict[str, Any]) -> None:
        """Reject overlap and reused response identities instead of discarding state."""
        identity = event.get("message", {}).get("id")
        if (
            self._open
            or not isinstance(identity, str)
            or not 1 <= len(identity) <= 256
            or identity in self._response_ids
        ):
            raise ClaudeBridgeError.protocol_error(reason="message_start_invalid_or_overlapping")
        if len(self._response_ids) >= 10000:
            raise ClaudeBridgeError(
                code="buffer_limit_exceeded", safe_message="Claude response identity limit exceeded."
            )
        self._response_ids.add(identity)
        self.response_id = identity
        self.text = ""
        self.calls = ()
        self._blocks = {}
        self._echoes = []
        self._stop_reason = None
        self.usage = ClaudeUsageDAO.from_native(payload=event["message"].get("usage"))
        self._open = True

    def _start_block(self, *, index: int, event: dict[str, Any]) -> None:
        """Preserve source order and prevent duplicate or overlapping blocks."""
        if index != len(self._blocks) or any(not b.stopped for b in self._blocks.values()):
            raise ClaudeBridgeError.protocol_error(reason="block_start_out_of_order")
        raw = event.get("content_block")
        if not isinstance(raw, dict) or {"stopped", "partial_json"}.intersection(raw):
            raise ClaudeBridgeError.protocol_error(reason="block_start_payload_invalid")
        try:
            block = NativeBlock.model_validate(raw)
        except ValidationError:
            raise ClaudeBridgeError.protocol_error(reason="block_start_schema_invalid") from None
        if block.type not in {"text", "tool_use", "thinking"}:
            raise ClaudeBridgeError.protocol_error(reason="block_start_type_unsupported")
        self._blocks[index] = block

    def _complete(self) -> None:
        """Commit calls only for a complete, nontruncated tool-use response."""
        if any(not b.stopped for b in self._blocks.values()):
            raise ClaudeBridgeError.protocol_error(reason="response_has_unstopped_block")
        # No message_delta means the response was cut off (abort or interrupt).
        if self._stop_reason is None:
            raise ClaudeBridgeError.protocol_error(reason="response_missing_stop_reason")
        tools = [b for b in self._blocks.values() if b.type == "tool_use"]
        if tools and self._stop_reason != "tool_use":
            raise ClaudeBridgeError.protocol_error(reason="tool_use_stop_reason_mismatch")
        if not tools and self._stop_reason == "refusal":
            raise ClaudeBridgeError(
                code="response_refused",
                safe_message=(
                    "Claude's safety filter stopped this response. Rephrase the request or use another model."
                ),
            )
        if not tools and self._stop_reason not in _TEXT_STOP_REASONS:
            log_warning(f"Claude response stop reason unsupported stop_reason={self._logged_stop_reason()}")
            raise ClaudeBridgeError.protocol_error(reason="text_stop_reason_unsupported")
        # The response ended on tool_use, so unreadable input is a call the CLI refused itself.
        # Every other native call is validated, and IDs are unique across all calls, before
        # anything is published; only readable Slo tools then become executable calls.
        rejected_tools = [tool for tool in tools if tool.has_unreadable_input()]
        readable_tools = [tool for tool in tools if not tool.has_unreadable_input()]
        for tool in readable_tools:
            tool.validated_arguments()
        if len({tool.id for tool in tools}) != len(tools):
            raise ClaudeBridgeError.protocol_error(reason="tool_call_ids_duplicated")
        self._record_rejected_tools(rejected_tools=rejected_tools)
        calls = tuple(tool.complete_call() for tool in readable_tools if tool.is_slo_tool())
        snapshot = tuple(self._blocks.values())
        for echo in self._echoes:
            self._validate_fragment(fragment=echo, snapshot=snapshot)
        self._snapshots[self.response_id] = snapshot
        self.calls = calls
        self._open = False

    def _logged_stop_reason(self) -> str:
        """Return the stop reason when it is a short snake_case name, else a fixed placeholder."""
        reason: str = self._stop_reason or ""
        return reason if _STOP_REASON_NAME.fullmatch(reason) else "unrecognized"

    def validate_result_text(self, *, result: str | None) -> None:
        """Accept a final result that is absent, equals all streamed text, or equals the last text block.

        Claude may print only its last text block as the result when an answer holds
        several blocks. The host keeps the full streamed text either way.

        Args:
            result: The ``result`` text of the terminal message, if any.

        Raises:
            ClaudeBridgeError: ``stream_protocol_failed`` for any other text.
        """
        if result is None or result == self.text:
            return
        text_blocks: list[NativeBlock] = [b for b in self._blocks.values() if b.type == "text"]
        if text_blocks and result == text_blocks[-1].text:
            return
        log_warning(
            "Claude result contradicted streamed text reason=result_text_mismatch "
            f"result_length={len(result)} streamed_length={len(self.text)} "
            f"text_block_lengths={[len(b.text) for b in text_blocks]}"
        )
        raise ClaudeBridgeError(
            code="stream_protocol_failed", safe_message="Claude result contradicted streamed text."
        )

    def _record_rejected_tools(self, *, rejected_tools: list[NativeBlock]) -> None:
        """Log refused unreadable calls and fail when they repeat across responses.

        The CLI has already answered each refused call with an error result, so the
        model may retry within this invocation. Logs carry identities and sizes only:
        tool input may hold file contents or secrets.

        Args:
            rejected_tools (list[NativeBlock]): This response's unreadable tool calls.

        Raises:
            ClaudeBridgeError: ``tool_input_malformed`` on reaching
                ``MAX_REJECTED_RESPONSES_IN_A_ROW`` consecutive rejected responses.
        """
        if not rejected_tools:
            self._rejected_responses_in_a_row = 0
            return
        self._rejected_responses_in_a_row += 1
        for tool in rejected_tools:
            log_warning(
                "Claude tool call skipped: input is not JSON; the CLI refused it "
                f"response_id={self.response_id} tool_name={tool.name} tool_call_id={tool.id} "
                f"input_bytes={len(tool.partial_json.encode())} "
                f"rejected_in_a_row={self._rejected_responses_in_a_row}"
            )
        if self._rejected_responses_in_a_row >= self.MAX_REJECTED_RESPONSES_IN_A_ROW:
            raise ClaudeBridgeError.tool_input_malformed(rejected_in_a_row=self._rejected_responses_in_a_row)

    def validate_terminal(self) -> None:
        """No successful terminal result may conceal an unfinished response."""
        if self._open:
            raise ClaudeBridgeError.protocol_error(reason="terminal_with_open_response")

    def reconcile_echo(self, *, message: AssistantMessage) -> None:
        """Validate a response-scoped fragment without publishing its content.

        The SDK preserves message_id (response identity) and uuid (delivery
        identity). Missing IDs in older SDK-shaped callers bind only to the
        current response. Open responses defer content comparison to message_stop.

        Args:
            message (AssistantMessage): Native fragment from the SDK parser.

        Raises:
            ClaudeBridgeError: Unknown identity, conflicting replay or content.
        """
        self._admit(value=asdict(message))
        self.validate_scope(session_id=message.session_id, parent_tool_use_id=message.parent_tool_use_id)
        identity = message.message_id
        if identity is not None and not isinstance(identity, str):
            raise ClaudeBridgeError.protocol_error(reason="echo_message_id_invalid")
        if identity is None or identity == "":
            identity = self.response_id
        if identity not in self._response_ids or message.parent_tool_use_id or message.error:
            raise ClaudeBridgeError.protocol_error(reason="echo_response_unknown")
        fragment = tuple(self._echo_block(block=block) for block in message.content)
        fragment_key = NativeResponseAssembly.json_identity(value=[b.model_dump() for b in fragment])
        if message.uuid:
            previous = self._fragment_ids.get(message.uuid)
            if previous is not None and previous != (identity, fragment_key):
                raise ClaudeBridgeError.protocol_error(reason="echo_uuid_conflict")
            self._fragment_ids[message.uuid] = (identity, fragment_key)
        if identity == self.response_id and self._open:
            if not any(
                NativeResponseAssembly.json_identity(value=[b.model_dump() for b in echo]) == fragment_key
                for echo in self._echoes
            ):
                self._echoes.append(fragment)
            return
        self._validate_fragment(fragment=fragment, snapshot=self._snapshots[identity])

    @staticmethod
    def _echo_block(*, block: object) -> NativeBlock:
        """Normalize supported SDK blocks while preserving kind and tool identity."""
        kinds = {TextBlock: "text", ThinkingBlock: "thinking", ToolUseBlock: "tool_use"}
        kind = kinds.get(type(block))
        if kind is None or not isinstance(block, (TextBlock, ThinkingBlock, ToolUseBlock)):
            raise ClaudeBridgeError.protocol_error(reason="echo_block_type_unsupported")
        try:
            return NativeBlock.model_validate({"type": kind, **asdict(block)})
        except (ValidationError, TypeError):
            raise ClaudeBridgeError.protocol_error(reason="echo_block_schema_invalid") from None

    @staticmethod
    def _validate_fragment(*, fragment: tuple[NativeBlock, ...], snapshot: tuple[NativeBlock, ...]) -> None:
        """Require an ordered subset of complete blocks, not flattened response text.

        Echoes are corroboration only: repeated identical blocks never append
        output. Tool IDs and exact payloads distinguish otherwise identical calls.
        """
        remaining = iter(snapshot)
        for echoed in fragment:
            if not any(
                NativeResponseAssembly._same_block(echoed=echoed, streamed=block) for block in remaining
            ):
                raise ClaudeBridgeError.protocol_error(reason="echo_block_mismatch")

    @staticmethod
    def _same_block(*, echoed: NativeBlock, streamed: NativeBlock) -> bool:
        """Compare semantic payloads independently of stream completion bookkeeping."""
        if echoed.type != streamed.type:
            return False
        if streamed.has_unreadable_input():
            return streamed.is_echo_of_unreadable_call(echoed=echoed)
        if echoed.type == "tool_use":
            return (
                echoed.id == streamed.id
                and echoed.name == streamed.name
                and NativeResponseAssembly.same_tool_arguments(
                    streamed=streamed.validated_arguments(), received=echoed.validated_arguments()
                )
            )
        if echoed.type == "text":
            return echoed.text == streamed.text
        return echoed.thinking == streamed.thinking and echoed.signature == streamed.signature

    @classmethod
    def same_tool_arguments(cls, *, streamed: dict[str, Any], received: dict[str, Any]) -> bool:
        """Return True when ``received`` equals ``streamed`` exactly or as the CLI rewrites it.

        The bundled CLI decodes escape tokens inside tool-input strings before echoing
        or calling back. This is the only place that comparison lives; the streamed
        arguments stay the ones Slo publishes and executes.

        Args:
            streamed: Arguments decoded from the model's streamed input.
            received: Arguments echoed or called back by the CLI.

        Raises:
            ClaudeBridgeError: Either side is nonfinite, recursive or unsupported JSON.
        """
        received_identity = cls.json_identity(value=received)
        return received_identity in (
            cls.json_identity(value=streamed),
            cls.json_identity(value=ClaudeCliInputRewrite.apply(arguments=streamed)),
        )

    @classmethod
    def json_identity(cls, *, value: object) -> str:
        """Encode finite JSON for native admission and exact replay comparison.

        Args:
            value: Borrowed native value; never mutated or retained here.

        Returns:
            Canonical JSON with sorted object keys, ordered arrays and exact
            numeric representation (including booleans distinct from numbers).

        Raises:
            ClaudeBridgeError: Nonfinite, recursive or unsupported JSON content.
        """
        try:
            return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (ValueError, TypeError, RecursionError):
            raise ClaudeBridgeError.protocol_error(reason="json_value_not_finite_json") from None
