"""Input-schema policy for third-party MCP tools: standard JSON Schema with safety bounds only."""

from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING, Optional

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, ConfigDict, Field
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012

from src.connectors.errors import ConnectorConfigError

if TYPE_CHECKING:
    from referencing._core import Resolver

_MAX_SCHEMA_DEPTH: int = 8
_MAX_REASON_LENGTH: int = 200
_SCHEMA_KEYWORDS: frozenset[str] = frozenset(
    {
        "items",
        "additionalItems",
        "additionalProperties",
        "contains",
        "not",
        "if",
        "then",
        "else",
        "propertyNames",
        "unevaluatedItems",
        "unevaluatedProperties",
    }
)
_SCHEMA_LIST_KEYWORDS: frozenset[str] = frozenset({"allOf", "anyOf", "oneOf", "prefixItems", "items"})
_SCHEMA_MAP_KEYWORDS: frozenset[str] = frozenset(
    {"properties", "patternProperties", "dependentSchemas", "$defs", "definitions"}
)
_REFERENCE_KEYWORDS: tuple[str, ...] = ("$ref", "$dynamicRef")
# Applicators that re-validate the same instance; a reference loop through only these never terminates.
_IN_PLACE_KEYWORDS: frozenset[str] = frozenset(
    {"allOf", "anyOf", "oneOf", "not", "if", "then", "else", "dependentSchemas"}
)


class UnsupportedToolInputSchemaError(ConnectorConfigError):
    """Raise when one MCP tool's input schema is unusable; names the tool and the reason.

    The error code stays ``unsupported_input_schema``; ``tool_name`` and ``reason`` come from an untrusted
    server and are never part of the error message.
    """

    def __init__(self, *, tool_name: str, reason: str) -> None:
        """Keep the shared error code and attach the rejected tool and reason.

        Args:
            tool_name (str): Upstream MCP tool name.
            reason (str): Rejected keyword or condition.
        """
        super().__init__("unsupported_input_schema")
        self.tool_name: str = tool_name
        self.reason: str = reason


class McpSkippedToolDAO(BaseModel):
    """One MCP tool left out of discovery because its input schema is unusable."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    tool_name: str = Field(description="Upstream tool name, control characters removed and secrets redacted.")
    reason: str = Field(description="Rejected keyword or condition, bounded and secrets redacted.")

    def warning_text(self) -> str:
        """Render the operator warning without the ``connector warning:`` prefix the CLI adds."""
        return f'skipped MCP tool "{self.tool_name}": unsupported_input_schema ({self.reason})'


class McpToolSchemaPolicy:
    """Accept standard JSON Schema from MCP servers; reject only what cannot be used safely.

    A schema is accepted when its root type is ``object``, it is a valid Draft 2020-12 schema, every
    ``$ref`` points inside the document and resolves there without a network, no reference loop
    re-validates the same value forever, every top-level property can be a typed argument field, and no
    subschema nests deeper than eight levels. Arguments are
    still validated against the full schema before every call, so these checks keep that validation
    from failing with anything other than a clean rejection.
    """

    def ensure_accepted(self, *, tool_name: str, schema: dict[str, object]) -> None:
        """Raise when the schema cannot be offered to the model or used to validate arguments.

        Args:
            tool_name (str): Upstream tool name, used only in the raised error.
            schema (dict[str, object]): The tool's input JSON Schema.

        Raises:
            UnsupportedToolInputSchemaError: Non-object root, remote reference, excessive depth or an
                invalid schema; ``reason`` names which.
        """
        reason: Optional[str] = self._rejection_reason(schema=schema)
        if reason is not None:
            raise UnsupportedToolInputSchemaError(tool_name=tool_name, reason=reason[:_MAX_REASON_LENGTH])

    def _rejection_reason(self, *, schema: dict[str, object]) -> Optional[str]:
        """Return the first reason the schema is unusable, or ``None`` when it is accepted."""
        if schema.get("type") != "object":
            return "root type is not object"
        for subschema, depth in self._walk(schema=schema, depth=0):
            if depth > _MAX_SCHEMA_DEPTH:
                return f"depth exceeds {_MAX_SCHEMA_DEPTH}"
            for keyword in _REFERENCE_KEYWORDS:
                reference: object = subschema.get(keyword)
                if reference is not None and not (isinstance(reference, str) and reference.startswith("#")):
                    return f"{keyword} is not local: {reference}"
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError as error:
            location: str = "/".join(str(part) for part in error.path)
            return f"{location}: {error.message}" if location else error.message
        argument_reason: Optional[str] = self._argument_rejection_reason(schema=schema)
        return argument_reason or self._reference_rejection_reason(schema=schema)

    @staticmethod
    def _argument_rejection_reason(*, schema: dict[str, object]) -> Optional[str]:
        """Reject top-level properties the tool factory cannot carry as typed argument fields.

        ``ConnectorToolFactory`` builds one Pydantic field per top-level property, so each name must be a
        Python identifier without a leading underscore and each property schema must be an object.
        """
        properties: object = schema.get("properties", {})
        if not isinstance(properties, dict):
            return "properties is not an object"
        for name, property_schema in properties.items():
            if not (isinstance(name, str) and name.isidentifier() and not name.startswith("_")):
                return f'property "{name}" is not a valid argument name'
            if not isinstance(property_schema, dict):
                return f'property "{name}" schema is not an object'
        return None

    def _reference_rejection_reason(self, *, schema: dict[str, object]) -> Optional[str]:
        """Resolve every reference offline and reject unresolvable targets and in-place reference loops.

        The registry has no retriever, so a reference that leaves the document fails instead of fetching.
        """
        root_resource = DRAFT202012.create_resource(schema)
        root_uri: str = root_resource.id() or ""
        root_resolver: Resolver[object] = (
            Registry().with_resource(uri=root_uri, resource=root_resource).resolver(base_uri=root_uri)
        )
        in_place_edges: dict[int, list[int]] = {}
        pending: list[tuple[dict[str, object], Resolver[object]]] = [(schema, root_resolver)]
        while pending:
            node, resolver = pending.pop()
            if id(node) in in_place_edges:
                continue
            in_place_edges[id(node)] = []
            for keyword, value in node.items():
                for child in self._child_schemas(keyword=keyword, value=value):
                    pending.append((child, resolver.in_subresource(DRAFT202012.create_resource(child))))
                    if keyword in _IN_PLACE_KEYWORDS:
                        in_place_edges[id(node)].append(id(child))
            for keyword in _REFERENCE_KEYWORDS:
                reference: object = node.get(keyword)
                if not isinstance(reference, str):
                    continue
                try:
                    resolved = resolver.lookup(reference)
                except Unresolvable:
                    return f"{keyword} does not resolve: {reference}"
                if not isinstance(resolved.contents, (dict, bool)):
                    return f"{keyword} does not point to a schema: {reference}"
                if isinstance(resolved.contents, dict):
                    pending.append((resolved.contents, resolved.resolver))
                    in_place_edges[id(node)].append(id(resolved.contents))
        return "$ref cycle consumes no input" if self._has_cycle(edges=in_place_edges) else None

    @staticmethod
    def _has_cycle(*, edges: dict[int, list[int]]) -> bool:
        """Return whether the directed graph has a cycle, using an iterative depth-first search."""
        finished: set[int] = set()
        for start in edges:
            if start in finished:
                continue
            on_path: set[int] = {start}
            stack: list[tuple[int, Iterator[int]]] = [(start, iter(edges[start]))]
            while stack:
                node, children = stack[-1]
                child: Optional[int] = next(children, None)
                if child is None:
                    stack.pop()
                    on_path.discard(node)
                    finished.add(node)
                elif child in on_path:
                    return True
                elif child not in finished:
                    on_path.add(child)
                    stack.append((child, iter(edges.get(child, []))))
        return False

    def _walk(self, *, schema: dict[str, object], depth: int) -> Iterator[tuple[dict[str, object], int]]:
        """Yield every subschema with its nesting depth, stopping one level past the bound."""
        yield schema, depth
        if depth > _MAX_SCHEMA_DEPTH:
            return
        for keyword, value in schema.items():
            for child in self._child_schemas(keyword=keyword, value=value):
                yield from self._walk(schema=child, depth=depth + 1)

    @staticmethod
    def _child_schemas(*, keyword: str, value: object) -> tuple[dict[str, object], ...]:
        """Return the subschemas a keyword holds; data keywords such as ``enum`` or ``default`` hold none."""
        if keyword in _SCHEMA_KEYWORDS and isinstance(value, dict):
            return (value,)
        if keyword in _SCHEMA_LIST_KEYWORDS and isinstance(value, list):
            return tuple(member for member in value if isinstance(member, dict))
        if keyword in _SCHEMA_MAP_KEYWORDS and isinstance(value, dict):
            return tuple(member for member in value.values() if isinstance(member, dict))
        return ()
