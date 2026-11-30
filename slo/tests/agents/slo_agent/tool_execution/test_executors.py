"""Tests for tool-batch executors."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path

import json

import pytest
from langchain_core.tools import StructuredTool, tool
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

from src.agents.slo_agent.tool_execution import (
    ConcurrentToolExecutor,
    SequentialToolExecutor,
    ToolConcurrencyClass,
    ToolExecutionPlanDAO,
)
from src.agents.slo_agent.tool_execution.dao import ToolCallEnvelopeDAO, ToolResultDAO
from src.agents.tools.read import read_tool
from src.connectors.adapters.gmail.client import GmailUncertainWriteError
from src.connectors.adapters.google_drive_docs.errors import GoogleDocsRevisionConflictError


@tool
async def delayed_alpha() -> str:
    """Return after a longer delay."""
    await asyncio.sleep(delay=0.02)
    return "alpha"


@tool
async def delayed_beta() -> str:
    """Return after a shorter delay."""
    await asyncio.sleep(delay=0.001)
    return "beta"


@tool
async def delayed_record_a() -> str:
    """Return A after recording execution order."""
    await asyncio.sleep(delay=0)
    return "a"


@tool
async def delayed_record_b() -> str:
    """Return B after recording execution order."""
    await asyncio.sleep(delay=0)
    return "b"


@tool
async def broken_read() -> str:
    """Always raise for executor error tests."""
    raise RuntimeError("boom")


@tool
async def broken_connector_read() -> str:
    """Raise a secret-bearing provider error through the connector boundary."""
    raise RuntimeError("private token text must not cross the tool boundary")


broken_connector_read.metadata = {"connector_action_class": "read"}


def _concurrent_plan() -> ToolExecutionPlanDAO:
    """Build a two-call read-only concurrent plan."""
    return ToolExecutionPlanDAO(
        run_concurrently=True,
        calls=[
            ToolCallEnvelopeDAO(
                source_index=0,
                call={"id": "1", "name": "delayed_alpha", "args": {}},
                concurrency_class=ToolConcurrencyClass.READ_ONLY,
            ),
            ToolCallEnvelopeDAO(
                source_index=1,
                call={"id": "2", "name": "delayed_beta", "args": {}},
                concurrency_class=ToolConcurrencyClass.READ_ONLY,
            ),
        ],
    )


def _read_envelope(*, path: str, call_id: str = "tc_img") -> ToolCallEnvelopeDAO:
    """Build an envelope that calls the production read tool."""
    return ToolCallEnvelopeDAO(
        source_index=0,
        call={"id": call_id, "name": "read", "args": {"path": path}},
        concurrency_class=ToolConcurrencyClass.READ_ONLY,
    )


@pytest.mark.asyncio
async def test_sequential_executor_executes_calls_in_source_order() -> None:
    """Sequential executor should preserve source-order results."""
    executor = SequentialToolExecutor(
        tools_by_name={
            "delayed_record_a": delayed_record_a,
            "delayed_record_b": delayed_record_b,
        }
    )
    plan = ToolExecutionPlanDAO(
        run_concurrently=False,
        calls=[
            ToolCallEnvelopeDAO(
                source_index=0,
                call={"id": "1", "name": "delayed_record_a", "args": {}},
                concurrency_class=ToolConcurrencyClass.READ_ONLY,
            ),
            ToolCallEnvelopeDAO(
                source_index=1,
                call={"id": "2", "name": "delayed_record_b", "args": {}},
                concurrency_class=ToolConcurrencyClass.MUTATING,
            ),
        ],
    )

    result = await executor.execute(plan=plan)

    assert [message.name for message in result] == ["delayed_record_a", "delayed_record_b"]
    assert [message.content for message in result] == ["a", "b"]


@pytest.mark.asyncio
async def test_concurrent_executor_reorders_results_back_to_source_order() -> None:
    """Concurrent completion order should not change returned message order."""
    executor = ConcurrentToolExecutor(
        tools_by_name={
            "delayed_alpha": delayed_alpha,
            "delayed_beta": delayed_beta,
        }
    )

    result = await executor.execute(plan=_concurrent_plan())

    assert [message.name for message in result] == ["delayed_alpha", "delayed_beta"]
    assert [message.content for message in result] == ["alpha", "beta"]


@pytest.mark.asyncio
async def test_concurrent_executor_surfaces_tool_error_as_error_tool_message() -> None:
    """Raised tool errors should become error ToolMessages."""
    executor = ConcurrentToolExecutor(tools_by_name={"broken_read": broken_read})
    plan = ToolExecutionPlanDAO(
        run_concurrently=True,
        calls=[
            ToolCallEnvelopeDAO(
                source_index=0,
                call={"id": "1", "name": "broken_read", "args": {}},
                concurrency_class=ToolConcurrencyClass.READ_ONLY,
            ),
        ],
    )

    result = await executor.execute(plan=plan)

    assert result[0].status == "error"
    assert "boom" in str(result[0].content)


@pytest.mark.asyncio
async def test_connector_tool_failure_hides_private_exception_text(caplog: pytest.LogCaptureFixture) -> None:
    """Return a fixed safe connector error without logging private exception text."""
    executor: SequentialToolExecutor = SequentialToolExecutor(
        tools_by_name={"connector_read": broken_connector_read}
    )
    plan: ToolExecutionPlanDAO = ToolExecutionPlanDAO(
        run_concurrently=False,
        calls=[
            ToolCallEnvelopeDAO(
                source_index=0,
                call={"id": "connector-error", "name": "connector_read", "args": {}},
                concurrency_class=ToolConcurrencyClass.READ_ONLY,
            )
        ],
    )

    result = await executor.execute(plan=plan)

    assert result[0].status == "error"
    assert str(result[0].content) == "Error: connector_action_failed"
    assert "private token text" not in str(result[0].content)
    connector_error_records = [record for record in caplog.records if record.name == "slo"]
    assert connector_error_records
    assert all(not hasattr(record, "e") for record in connector_error_records)


def _single_connector_plan(*, tool_name: str, args: dict[str, object]) -> ToolExecutionPlanDAO:
    """Build a one-call sequential plan for a connector tool."""
    return ToolExecutionPlanDAO(
        run_concurrently=False,
        calls=[
            ToolCallEnvelopeDAO(
                source_index=0,
                call={"id": "connector-call", "name": tool_name, "args": args},
                concurrency_class=ToolConcurrencyClass.MUTATING,
            )
        ],
    )


@pytest.mark.asyncio
async def test_connector_uncertain_write_error_reaches_model_with_recovery_guidance() -> None:
    """Render the service-redacted code, exact class, recovery IDs and hint, never exception args."""

    @tool
    async def uncertain_connector_send() -> str:
        """Raise the typed uncertain write the connector service re-raises after auditing."""
        error: GmailUncertainWriteError = GmailUncertainWriteError(
            error_code="uncertain_send_outcome", client_message_id="<slo-1@example.test>"
        )
        error.args = ("raw provider text must stay private",)
        raise error

    uncertain_connector_send.metadata = {"connector_action_class": "mutating"}
    executor: SequentialToolExecutor = SequentialToolExecutor(
        tools_by_name={"connector_send": uncertain_connector_send}
    )

    result = await executor.execute(plan=_single_connector_plan(tool_name="connector_send", args={}))

    assert result[0].status == "error"
    content: str = str(result[0].content)
    assert content.startswith("Error: connector_action_failed: ")
    assert json.loads(content.removeprefix("Error: connector_action_failed: ")) == {
        "error_type": "GmailUncertainWriteError",
        "error_code": "uncertain_send_outcome",
        "outcome_uncertain": True,
        "reconciliation_ids": {"client_message_id": "<slo-1@example.test>"},
        "verification_hint": (
            "Do not blindly resend; check Sent mail with gmail_search_messages "
            "using in:sent rfc822msgid:<id>, or check Drafts first."
        ),
    }
    assert "raw provider text" not in content


@pytest.mark.asyncio
async def test_connector_definite_error_reports_exact_subclass_without_uncertainty() -> None:
    """A deterministic connector rejection is reported as not uncertain, with its exact class."""

    @tool
    async def conflicting_connector_edit() -> str:
        """Raise a deterministic revision conflict that applied nothing."""
        raise GoogleDocsRevisionConflictError(document_id="doc_1234567890", expected_revision_id="r1")

    conflicting_connector_edit.metadata = {"connector_action_class": "mutating"}
    executor: SequentialToolExecutor = SequentialToolExecutor(
        tools_by_name={"connector_edit": conflicting_connector_edit}
    )

    result = await executor.execute(plan=_single_connector_plan(tool_name="connector_edit", args={}))

    assert result[0].status == "error"
    assert str(result[0].content) == (
        "Error: connector_action_failed: "
        '{"error_type":"GoogleDocsRevisionConflictError","error_code":"revision_conflict",'
        '"outcome_uncertain":false,"reconciliation_ids":{},"verification_hint":null}'
    )


@pytest.mark.asyncio
async def test_connector_argument_validation_failure_never_echoes_model_input() -> None:
    """Schema-invalid connector arguments fail before the service without echoing raw input."""

    class StrictConnectorArgumentsDAO(BaseModel):
        """Strict connector argument carrier."""

        model_config = ConfigDict(extra="forbid")

        count: int = Field(description="Positive count.", gt=0)

    async def strict_connector_read(count: int) -> str:
        """Return the validated count."""
        return str(count)

    strict_tool: StructuredTool = StructuredTool.from_function(
        coroutine=strict_connector_read,
        name="connector_strict_read",
        description="Read with strict arguments.",
        args_schema=StrictConnectorArgumentsDAO,
        metadata={"connector_action_class": "read"},
    )
    executor: SequentialToolExecutor = SequentialToolExecutor(
        tools_by_name={"connector_strict_read": strict_tool}
    )

    result = await executor.execute(
        plan=_single_connector_plan(
            tool_name="connector_strict_read", args={"count": 0, "leak": "model-supplied-secret-value"}
        )
    )

    assert result[0].status == "error"
    assert str(result[0].content) == (
        "Error: connector_action_failed: "
        '{"error_type":"ValidationError","error_code":"connector_arguments_invalid",'
        '"outcome_uncertain":false,"reconciliation_ids":{},"verification_hint":null}'
    )


@pytest.mark.asyncio
async def test_concurrent_executor_rejects_non_concurrent_plan() -> None:
    """Concurrent executor should reject a sequential plan."""
    executor = ConcurrentToolExecutor(tools_by_name={"delayed_alpha": delayed_alpha})
    plan = ToolExecutionPlanDAO(
        run_concurrently=False,
        calls=[
            ToolCallEnvelopeDAO(
                source_index=0,
                call={"id": "1", "name": "delayed_alpha", "args": {}},
                concurrency_class=ToolConcurrencyClass.READ_ONLY,
            ),
        ],
    )

    with pytest.raises(ValueError):
        await executor.execute(plan=plan)


@pytest.mark.asyncio
async def test_concurrent_executor_rejects_mutating_call() -> None:
    """Concurrent executor should reject a plan with a mutating call."""
    executor = ConcurrentToolExecutor(tools_by_name={"delayed_alpha": delayed_alpha})
    plan = ToolExecutionPlanDAO(
        run_concurrently=True,
        calls=[
            ToolCallEnvelopeDAO(
                source_index=0,
                call={"id": "1", "name": "delayed_alpha", "args": {}},
                concurrency_class=ToolConcurrencyClass.MUTATING,
            ),
        ],
    )

    with pytest.raises(ValueError):
        await executor.execute(plan=plan)


@pytest.mark.asyncio
async def test_read_image_through_executor_sets_image_reference(tmp_path: Path) -> None:
    """The real executor separates image content from its durable reference."""
    target: Path = tmp_path / "large.png"
    Image.new("RGB", (3000, 2000), color="red").save(target, format="PNG")
    executor = SequentialToolExecutor(tools_by_name={"read": read_tool})

    _, message = await executor._invoke_one(envelope=_read_envelope(path=str(target)))

    assert isinstance(message.content, list)
    assert isinstance(message.content, list)
    assert isinstance(message.content[0], dict)
    assert message.content[0]["type"] == "image"
    base64.b64decode(message.content[0]["source"]["data"])
    assert message.additional_kwargs["image_reference"].startswith("[image attached: large.png,")


@pytest.mark.asyncio
async def test_read_text_through_executor_has_no_image_reference(tmp_path: Path) -> None:
    """The executor preserves the existing text result path unchanged."""
    target: Path = tmp_path / "notes.txt"
    target.write_text("hello world")
    executor = SequentialToolExecutor(tools_by_name={"read": read_tool})

    _, message = await executor._invoke_one(envelope=_read_envelope(path=str(target)))

    assert isinstance(message.content, str)
    assert "hello world" in message.content
    assert message.additional_kwargs.get("image_reference") is None


@pytest.mark.asyncio
async def test_executor_splits_direct_tool_result_dao() -> None:
    """The executor preserves ToolResultDAO content and metadata separately."""

    @tool
    async def fake_image() -> ToolResultDAO:
        """Return structured content that exercises the executor split path."""
        return ToolResultDAO(
            content=[{"type": "image", "source": {"type": "base64", "data": "aGVsbG8="}}],
            image_reference="[image attached: x.png, 10x10, ref /x.png]",
        )

    executor = SequentialToolExecutor(tools_by_name={"fake_image": fake_image})
    envelope = ToolCallEnvelopeDAO(
        source_index=0,
        call={"id": "1", "name": "fake_image", "args": {}},
        concurrency_class=ToolConcurrencyClass.READ_ONLY,
    )

    _, message = await executor._invoke_one(envelope=envelope)

    assert isinstance(message.content, list)
    assert isinstance(message.content[0], dict)
    assert message.content[0]["type"] == "image"
    assert message.additional_kwargs["image_reference"] == "[image attached: x.png, 10x10, ref /x.png]"
