"""The MCP tool input-schema policy accepts standard JSON Schema and names what it rejects."""

from __future__ import annotations

import pytest
from jsonschema import Draft202012Validator

from src.connectors.errors import ConnectorConfigError
from src.connectors.mcp.tool_schema_policy import McpToolSchemaPolicy, UnsupportedToolInputSchemaError

_SDK_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "filters": {"type": "object", "additionalProperties": True, "title": "Filters"},
        "since": {
            "anyOf": [{"type": "string", "format": "date-time"}, {"type": "null"}],
            "default": None,
            "title": "Since",
        },
    },
    "required": ["filters"],
    "title": "with_dictArguments",
}


def _nested_schema(*, depth: int) -> dict[str, object]:
    """Return an object schema whose properties nest ``depth`` levels below the root."""
    schema: dict[str, object] = {"type": "string"}
    for _ in range(depth):
        schema = {"type": "object", "properties": {"inner": schema}}
    return schema


@pytest.mark.parametrize(
    "schema",
    [
        _SDK_SCHEMA,
        {"type": "object", "additionalProperties": {"type": "integer"}},
        {"type": "object", "allOf": [{"required": ["a"]}], "properties": {"a": {"type": "string"}}},
        {"type": "object", "properties": {"mode": {"enum": ["fast", "slow"], "examples": ["fast"]}}},
        {
            "type": "object",
            "properties": {"item": {"$ref": "#/$defs/Item"}},
            "$defs": {"Item": {"type": "object", "properties": {"name": {"type": "string"}}}},
        },
        _nested_schema(depth=8),
    ],
    ids=["sdk", "additional-properties-schema", "all-of", "enum-examples", "local-ref", "depth-8"],
)
def test_standard_schemas_are_accepted(schema: dict[str, object]) -> None:
    """Standard keywords used by real MCP servers pass."""
    McpToolSchemaPolicy().ensure_accepted(tool_name="tool", schema=schema)


@pytest.mark.parametrize(
    ("schema", "reason"),
    [
        ({"type": "string"}, "root type is not object"),
        (
            {"type": "object", "properties": {"x": {"$ref": "https://example.test/schema"}}},
            "$ref is not local: https://example.test/schema",
        ),
        ({"type": "object", "allOf": []}, "allOf: [] should be non-empty"),
        (_nested_schema(depth=9), "depth exceeds 8"),
        (
            {"type": "object", "properties": {"a": {"$ref": "#/$defs/missing"}}},
            "$ref does not resolve: #/$defs/missing",
        ),
        (
            {"type": "object", "properties": {"a": {"$id": "https://example.test/s", "$ref": "#/$defs/q"}}},
            "$ref does not resolve: #/$defs/q",
        ),
        (
            {"type": "object", "properties": {"a": {"$dynamicRef": "#meta"}}},
            "$dynamicRef does not resolve: #meta",
        ),
        (
            {
                "type": "object",
                "properties": {"a": {"$ref": "#/$defs/x"}},
                "$defs": {"x": {"anyOf": [{"$ref": "#/$defs/y"}]}, "y": {"$ref": "#/$defs/x"}},
            },
            "$ref cycle consumes no input",
        ),
        (
            {"type": "object", "required": ["a"], "properties": {"a": {"$ref": "#/required"}}},
            "$ref does not point to a schema: #/required",
        ),
        ({"type": "object", "properties": {"a": True}}, 'property "a" schema is not an object'),
        (
            {"type": "object", "properties": {"file-path": {"type": "string"}}},
            'property "file-path" is not a valid argument name',
        ),
        (
            {"type": "object", "properties": {"_x": {"type": "string"}}},
            'property "_x" is not a valid argument name',
        ),
    ],
    ids=[
        "non-object-root",
        "remote-ref",
        "invalid-schema",
        "too-deep",
        "missing-ref-target",
        "ref-under-nested-id",
        "missing-dynamic-anchor",
        "in-place-ref-cycle",
        "ref-to-non-schema",
        "boolean-property-schema",
        "hyphenated-property-name",
        "underscore-property-name",
    ],
)
def test_unusable_schemas_are_rejected_with_the_tool_and_reason(
    schema: dict[str, object], reason: str
) -> None:
    """A rejection keeps the shared error code and names the tool and the reason."""
    with pytest.raises(ConnectorConfigError) as error:
        McpToolSchemaPolicy().ensure_accepted(tool_name="bad-tool", schema=schema)

    assert isinstance(error.value, UnsupportedToolInputSchemaError)
    assert error.value.error_code == "unsupported_input_schema"
    assert (error.value.tool_name, error.value.reason) == ("bad-tool", reason)


def test_recursive_schema_through_properties_is_accepted_and_validates_offline() -> None:
    """A tree-shaped schema recursing through ``properties`` passes and validates without a network."""
    schema: dict[str, object] = {
        "$id": "https://example.test/tree",
        "type": "object",
        "properties": {"node": {"$ref": "#/$defs/Node"}},
        "$defs": {
            "Node": {
                "type": "object",
                "properties": {"children": {"type": "array", "items": {"$ref": "#/$defs/Node"}}},
            }
        },
    }

    McpToolSchemaPolicy().ensure_accepted(tool_name="tree", schema=schema)

    validator: Draft202012Validator = Draft202012Validator(schema)
    assert validator.is_valid({"node": {"children": [{"children": []}]}})
    assert not validator.is_valid({"node": {"children": [{"children": 1}]}})
