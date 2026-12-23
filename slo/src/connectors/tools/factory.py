"""Build bounded LangChain tools from cached connector action declarations."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any, Optional, cast

from jsonschema import Draft202012Validator
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, ConfigDict, Field, create_model, model_validator

from src.connectors.dao import (
    ActiveBindingSnapshotDAO,
    ActiveConnectorSnapshotDAO,
    ConnectorActionClass,
    ConnectorActionSpecDAO,
)
from src.connectors.errors import ConnectorConfigError
from src.connectors.permissions.confirmation import ConfirmationGateHolder
from src.connectors.repository import ConnectorMetadataRepository
from src.connectors.service import ConnectorActionRequestDAO, ConnectorService, ToolInputSchemaPolicy

_CANONICAL_ACTION_PREFIXES_BY_CONNECTOR: dict[str, tuple[str, ...]] = {
    "gmail": ("gmail_",),
    "google_drive_docs": ("google_drive_", "google_docs_"),
    "telegram_tdlib": ("telegram_",),
}
_SCHEMA_METADATA_KEYWORDS: frozenset[str] = frozenset({"title", "description", "default"})
_SCHEMA_UNSUPPORTED_KEYWORDS: frozenset[str] = frozenset(
    {"allOf", "not", "if", "then", "else", "patternProperties"}
)
_SCHEMA_TYPE_KEYWORDS: dict[str, frozenset[str]] = {
    "string": frozenset({"minLength", "maxLength", "pattern", "enum", "const"}),
    "integer": frozenset({"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "enum", "const"}),
    "number": frozenset({"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "const"}),
    "boolean": frozenset({"const"}),
    "null": frozenset(),
    "array": frozenset({"items", "minItems", "maxItems"}),
    "object": frozenset(
        {"properties", "required", "additionalProperties", "anyOf", "oneOf", "discriminator"}
    ),
}


class ConnectorToolBridge:
    """Translate one LangChain invocation into the connector service's action request."""

    def __init__(
        self,
        *,
        service: ConnectorService,
        gate_holder: ConfirmationGateHolder,
        connector_id: str,
        action_spec: ConnectorActionSpecDAO,
    ) -> None:
        """Retain only the action identity and session-owned service/gate capabilities."""
        self._service: ConnectorService = service
        self._gate_holder: ConfirmationGateHolder = gate_holder
        self._connector_id: str = connector_id
        self._action_spec: ConnectorActionSpecDAO = action_spec

    async def invoke(self, *, arguments: dict[str, object], config: Optional[RunnableConfig] = None) -> str:
        """Require executor correlation and return one service result as model-visible JSON."""
        configurable: object = (config or {}).get("configurable", {})
        tool_call_id: object = (
            configurable.get("slo_tool_call_id") if isinstance(configurable, Mapping) else None
        )
        if not isinstance(tool_call_id, str) or not tool_call_id:
            raise ConnectorConfigError("missing_tool_call_id")
        action_result = await self._service.execute_action(
            request=ConnectorActionRequestDAO(
                connector_id=self._connector_id,
                action_id=self._action_spec.action_id,
                tool_call_id=tool_call_id,
                arguments=arguments,
            ),
            gate_holder=self._gate_holder,
        )
        return action_result.model_dump_json()


class ConnectorToolFactory:
    """Build only eligible cached connector tools without writes or credential reads."""

    @staticmethod
    def read_active_tool_names_sync(*, connectors_dir: Optional[Path] = None) -> frozenset[str]:
        """Read cached connector tool names without creating SQLite or accessing credentials.

        Args:
            connectors_dir (Optional[Path]): Connector data root override. Defaults to configured storage.

        Returns:
            frozenset[str]: Canonical names declared by currently connected cached bindings.
        """
        active_snapshot: ActiveConnectorSnapshotDAO = ConnectorMetadataRepository(
            connectors_dir=connectors_dir
        ).read_active_snapshot_sync()
        return frozenset(
            ConnectorToolFactory._tool_name(
                connector_id=active_binding.binding.connector_id,
                action_id=action_spec.action_id,
            )
            for active_binding in active_snapshot.bindings
            if active_binding.binding.enabled
            for action_spec in active_binding.binding.cached_actions
        )

    @staticmethod
    def build_active_tools(
        *,
        service: ConnectorService,
        gate_holder: ConfirmationGateHolder,
        existing_tool_names: frozenset[str] = frozenset(),
    ) -> list[BaseTool]:
        """Read a no-write snapshot and build uniquely named tools for eligible active bindings.

        Args:
            service (ConnectorService): Session-owned service exposing its read-only snapshot.
            gate_holder (ConfirmationGateHolder): Mutable live confirmation owner shared by tools.
            existing_tool_names (frozenset[str]): All already-bound local, plugin and legacy tool names.

        Returns:
            list[BaseTool]: Validated tools for active, enabled and statically eligible connectors.

        Raises:
            ConnectorConfigError: A cached schema is unsupported or tool names collide.
        """
        active_snapshot = service.read_active_snapshot_sync()
        tools: list[BaseTool] = []
        seen_tool_names: set[str] = set(existing_tool_names)
        for active_binding in active_snapshot.bindings:
            if not active_binding.binding.enabled:
                continue
            eligibility_report = service.inspect_binding_eligibility(
                binding=active_binding.binding,
                context="runtime",
            )
            if not eligibility_report.eligible:
                continue
            schema_policy: ToolInputSchemaPolicy = service.tool_input_schema_policy(
                binding=active_binding.binding
            )
            for action_spec in active_binding.binding.cached_actions:
                tool_name: str = ConnectorToolFactory._tool_name(
                    connector_id=active_binding.binding.connector_id,
                    action_id=action_spec.action_id,
                )
                if tool_name in seen_tool_names:
                    raise ConnectorConfigError("duplicate_tool_name")
                arguments_schema: type[BaseModel] = ConnectorToolFactory._build_arguments_schema(
                    connector_id=active_binding.binding.connector_id,
                    action_spec=action_spec,
                    schema_policy=schema_policy,
                )
                bridge: ConnectorToolBridge = ConnectorToolBridge(
                    service=service,
                    gate_holder=gate_holder,
                    connector_id=active_binding.binding.connector_id,
                    action_spec=action_spec,
                )
                connector_tool: StructuredTool = ConnectorToolFactory._build_connector_tool(
                    tool_name=tool_name,
                    action_spec=action_spec,
                    arguments_schema=arguments_schema,
                    bridge=bridge,
                )
                tools.append(connector_tool)
                seen_tool_names.add(tool_name)
        return tools

    @staticmethod
    def _tool_name(*, connector_id: str, action_id: str) -> str:
        """Retain canonical built-in action names and namespace custom suffixes."""
        canonical_prefixes: tuple[str, ...] = _CANONICAL_ACTION_PREFIXES_BY_CONNECTOR.get(connector_id, ())
        if any(action_id.startswith(prefix) for prefix in canonical_prefixes):
            return action_id
        return f"{connector_id}_{action_id}"

    @staticmethod
    def _build_connector_tool(
        *,
        tool_name: str,
        action_spec: ConnectorActionSpecDAO,
        arguments_schema: type[BaseModel],
        bridge: ConnectorToolBridge,
    ) -> StructuredTool:
        """Bind one action's bridge and strict schema into an independent LangChain tool."""

        async def invoke_connector_action(config: RunnableConfig, **arguments: object) -> str:
            """Pass validated schema arguments and executor config to this action's bridge."""
            return await bridge.invoke(arguments=arguments, config=config)

        return StructuredTool.from_function(
            coroutine=invoke_connector_action,
            name=tool_name,
            description=action_spec.description,
            args_schema=arguments_schema,
            metadata={"connector_action_class": action_spec.action_class.value},
        )

    @staticmethod
    def _build_arguments_schema(
        *,
        connector_id: str,
        action_spec: ConnectorActionSpecDAO,
        schema_policy: ToolInputSchemaPolicy,
    ) -> type[BaseModel]:
        """Retain and enforce the exact accepted JSON Schema on a strict Pydantic boundary.

        ``schema_policy`` (owned by the binding's adapter) decides which schemas are accepted.
        ``jsonschema`` performs the complete bounded schema validation, including exclusive ``oneOf``.
        The generated Pydantic fields supply LangChain's typed argument carrier; a pre-validator checks
        the original JSON object before any default or coercion can change its meaning.
        """
        schema: dict[str, object] = deepcopy(action_spec.input_json_schema)
        schema_policy.ensure_accepted(
            tool_name=action_spec.upstream_tool_name or action_spec.action_id, schema=schema
        )
        properties: object = schema.get("properties", {})
        required: object = schema.get("required", [])
        if not isinstance(properties, dict) or not isinstance(required, list):
            raise ConnectorConfigError("unsupported_input_schema")
        schema_validator: Draft202012Validator = Draft202012Validator(schema)
        fields: dict[str, tuple[object, object]] = {}
        for property_name, property_schema in properties.items():
            if not isinstance(property_name, str) or not property_name.isidentifier():
                raise ConnectorConfigError("unsupported_input_schema")
            if not isinstance(property_schema, dict):
                raise ConnectorConfigError("unsupported_input_schema")
            default: object = property_schema.get("default", ...)
            if property_name not in required and default is ...:
                default = None
            fields[property_name] = (
                object,
                Field(default=default, description=str(property_schema.get("description", property_name))),
            )

        def validate_connector_arguments(cls: type[BaseModel], value: object) -> object:
            """Reject non-JSON or schema-invalid arguments before Pydantic applies defaults."""
            if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
                raise ValueError("arguments must be a JSON object")
            arguments: dict[str, object] = dict(value)
            ConnectorToolFactory._ensure_finite_json(value=arguments)
            if next(schema_validator.iter_errors(arguments), None) is not None:
                raise ValueError("arguments do not satisfy the connector action schema")
            return arguments

        validators: dict[str, Any] = {
            "validate_connector_arguments": model_validator(mode="before")(validate_connector_arguments)
        }
        field_definitions: dict[str, tuple[Any, Any]] = cast(dict[str, tuple[Any, Any]], fields)
        schema_metadata: dict[str, Any] = cast(dict[str, Any], schema)
        return cast(
            type[BaseModel],
            create_model(
                f"{connector_id}_{action_spec.action_id}_ArgumentsDAO",
                __config__=ConfigDict(
                    extra="forbid", arbitrary_types_allowed=False, json_schema_extra=schema_metadata
                ),
                __validators__=validators,
                **cast(Any, field_definitions),
            ),
        )

    @staticmethod
    def ensure_supported_schema(*, schema: dict[str, object]) -> None:
        """Reject JSON Schema features outside the explicitly supported connector subset.

        Built-in connectors use this exact fail-closed schema policy through
        ``StrictToolInputSchemaPolicy``; MCP servers own a separate policy.
        """
        if schema.get("type") != "object" or not isinstance(schema.get("properties", {}), dict):
            raise ConnectorConfigError("unsupported_input_schema")
        definitions: object = schema.get("$defs", schema.get("definitions", {}))
        if not isinstance(definitions, dict):
            raise ConnectorConfigError("unsupported_input_schema")
        ConnectorToolFactory._ensure_schema_node(
            schema=schema,
            definitions=definitions,
            depth=0,
            resolving=frozenset(),
            is_root=True,
        )
        try:
            Draft202012Validator.check_schema(schema)
        except Exception:
            raise ConnectorConfigError("unsupported_input_schema") from None

    @staticmethod
    def _ensure_schema_node(
        *,
        schema: dict[str, object],
        definitions: object,
        depth: int,
        resolving: frozenset[str],
        is_root: bool,
    ) -> None:
        """Validate one supported schema node and its local references without lossy conversion."""
        if depth > 8 or _SCHEMA_UNSUPPORTED_KEYWORDS.intersection(schema):
            raise ConnectorConfigError("unsupported_input_schema")
        if "discriminator" in schema and not {"oneOf", "anyOf"}.intersection(schema):
            raise ConnectorConfigError("unsupported_input_schema")
        reference: object = schema.get("$ref")
        if reference is not None:
            ConnectorToolFactory._ensure_local_reference(
                reference=reference,
                schema=schema,
                definitions=definitions,
                depth=depth,
                resolving=resolving,
            )
            return
        schema_type: object = schema.get("type")
        is_union: bool = "oneOf" in schema or "anyOf" in schema
        if schema_type not in _SCHEMA_TYPE_KEYWORDS and not is_union:
            raise ConnectorConfigError("unsupported_input_schema")
        allowed_keywords: set[str] = set(_SCHEMA_METADATA_KEYWORDS) | {"type", "oneOf", "anyOf"}
        if is_union:
            allowed_keywords.add("discriminator")
        if schema_type in _SCHEMA_TYPE_KEYWORDS:
            allowed_keywords.update(_SCHEMA_TYPE_KEYWORDS[str(schema_type)])
        if schema_type == "object":
            allowed_keywords.update({"required", "additionalProperties"})
        if is_root:
            allowed_keywords.update({"$defs", "definitions"})
        if set(schema) - allowed_keywords:
            raise ConnectorConfigError("unsupported_input_schema")
        if schema.get("additionalProperties", False) is not False:
            raise ConnectorConfigError("unsupported_input_schema")
        if schema_type == "object":
            ConnectorToolFactory._ensure_object_schema(
                schema=schema,
                definitions=definitions,
                depth=depth,
                resolving=resolving,
                is_root=is_root,
            )
        if is_union:
            ConnectorToolFactory._ensure_union_schema(
                schema=schema,
                definitions=definitions,
                depth=depth,
                resolving=resolving,
            )
        if schema_type == "array":
            item_schema: object = schema.get("items")
            if not isinstance(item_schema, dict):
                raise ConnectorConfigError("unsupported_input_schema")
            ConnectorToolFactory._ensure_schema_node(
                schema=item_schema,
                definitions=definitions,
                depth=depth + 1,
                resolving=resolving,
                is_root=False,
            )

    @staticmethod
    def _ensure_union_schema(
        *,
        schema: dict[str, object],
        definitions: object,
        depth: int,
        resolving: frozenset[str],
    ) -> None:
        """Validate union branches carried by an array or an object property."""
        for alternative_keyword in ("oneOf", "anyOf"):
            alternatives: object = schema.get(alternative_keyword)
            if alternatives is None:
                continue
            if not isinstance(alternatives, list) or not alternatives:
                raise ConnectorConfigError("unsupported_input_schema")
            for alternative in alternatives:
                if not isinstance(alternative, dict):
                    raise ConnectorConfigError("unsupported_input_schema")
                ConnectorToolFactory._ensure_schema_node(
                    schema=alternative,
                    definitions=definitions,
                    depth=depth + 1,
                    resolving=resolving,
                    is_root=False,
                )

    @staticmethod
    def _ensure_object_schema(
        *,
        schema: dict[str, object],
        definitions: object,
        depth: int,
        resolving: frozenset[str],
        is_root: bool,
    ) -> None:
        """Validate properties, required names and exclusive alternative branches."""
        properties: object = schema.get("properties", {})
        required: object = schema.get("required", [])
        if not isinstance(properties, dict) or not isinstance(required, list):
            raise ConnectorConfigError("unsupported_input_schema")
        if any(not isinstance(name, str) or name not in properties for name in required):
            raise ConnectorConfigError("unsupported_input_schema")
        for property_schema in properties.values():
            if not isinstance(property_schema, dict):
                raise ConnectorConfigError("unsupported_input_schema")
            ConnectorToolFactory._ensure_schema_node(
                schema=property_schema,
                definitions=definitions,
                depth=depth + 1,
                resolving=resolving,
                is_root=False,
            )
        if is_root:
            ConnectorToolFactory._ensure_definitions(
                definitions=definitions, depth=depth, resolving=resolving
            )

    @staticmethod
    def _ensure_definitions(*, definitions: object, depth: int, resolving: frozenset[str]) -> None:
        """Validate each declared local definition, including unused cyclic definitions."""
        if not isinstance(definitions, dict):
            raise ConnectorConfigError("unsupported_input_schema")
        for definition in definitions.values():
            if not isinstance(definition, dict):
                raise ConnectorConfigError("unsupported_input_schema")
            ConnectorToolFactory._ensure_schema_node(
                schema=definition,
                definitions=definitions,
                depth=depth + 1,
                resolving=resolving,
                is_root=False,
            )

    @staticmethod
    def _ensure_local_reference(
        *,
        reference: object,
        schema: dict[str, object],
        definitions: object,
        depth: int,
        resolving: frozenset[str],
    ) -> None:
        """Resolve an acyclic local reference and reject unsupported reference siblings."""
        if (
            not isinstance(reference, str)
            or not reference.startswith(("#/$defs/", "#/definitions/"))
            or len(schema) != 1
            or reference in resolving
            or not isinstance(definitions, dict)
        ):
            raise ConnectorConfigError("unsupported_input_schema")
        definition_name: str = reference.rsplit("/", maxsplit=1)[-1].replace("~1", "/").replace("~0", "~")
        definition: object = definitions.get(definition_name)
        if not isinstance(definition, dict):
            raise ConnectorConfigError("unsupported_input_schema")
        ConnectorToolFactory._ensure_schema_node(
            schema=definition,
            definitions=definitions,
            depth=depth + 1,
            resolving=resolving | {reference},
            is_root=False,
        )

    @staticmethod
    def _ensure_finite_json(*, value: object) -> None:
        """Reject non-finite numbers and non-JSON values before schema validation."""
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("arguments must contain finite JSON numbers")
        if isinstance(value, Mapping):
            for member in value.values():
                ConnectorToolFactory._ensure_finite_json(value=member)
            return
        if isinstance(value, list):
            for member in value:
                ConnectorToolFactory._ensure_finite_json(value=member)
            return
        if value is None or isinstance(value, (bool, int, float, str)):
            return
        raise ValueError("arguments must contain JSON values")

    @staticmethod
    def is_read_only_tool(*, tool: BaseTool) -> bool:
        """Return whether a factory-built connector tool is declared READ-only."""
        metadata: object = tool.metadata or {}
        return (
            isinstance(metadata, Mapping)
            and metadata.get("connector_action_class") == ConnectorActionClass.READ.value
        )


class StrictToolInputSchemaPolicy:
    """The built-in connectors' fail-closed schema subset behind the shared policy interface."""

    def ensure_accepted(self, *, tool_name: str, schema: dict[str, object]) -> None:
        """Apply ``ConnectorToolFactory.ensure_supported_schema`` unchanged; ``tool_name`` is not used.

        Args:
            tool_name (str): Action name; part of the shared interface only.
            schema (dict[str, object]): Action input JSON Schema.

        Raises:
            ConnectorConfigError: ``unsupported_input_schema`` for any feature outside the subset.
        """
        ConnectorToolFactory.ensure_supported_schema(schema=schema)
