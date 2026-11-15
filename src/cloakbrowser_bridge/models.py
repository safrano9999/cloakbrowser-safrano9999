from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Literal

EngineName = Literal["latest", "146"]
ENGINE_NAMES: tuple[EngineName, EngineName] = ("latest", "146")


class SchemaConflictError(ValueError):
    """Raised when both engines advertise incompatible versions of one tool."""


@dataclass(frozen=True)
class UpstreamToolSpec:
    name: str
    description: str | None
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None = None
    annotations: dict[str, Any] | None = None
    title: str | None = None
    icons: list[dict[str, Any]] | None = None
    meta: dict[str, Any] | None = None


def _field(obj: Any, *names: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def tool_spec_from_mcp(tool: Any) -> UpstreamToolSpec:
    """Normalize an SDK Tool model from either camelCase or snake_case."""

    return UpstreamToolSpec(
        name=str(_field(tool, "name")),
        description=_field(tool, "description"),
        input_schema=copy.deepcopy(
            _field(tool, "input_schema", "inputSchema", default={}) or {}
        ),
        output_schema=copy.deepcopy(
            _field(tool, "output_schema", "outputSchema")
        ),
        annotations=copy.deepcopy(_field(tool, "annotations")),
        title=_field(tool, "title"),
        icons=copy.deepcopy(_field(tool, "icons")),
        meta=copy.deepcopy(_field(tool, "_meta", "meta")),
    )


def _schema_without_engine(schema: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(schema)
    properties = result.get("properties")
    if isinstance(properties, dict):
        properties.pop("engine", None)
    required = result.get("required")
    if isinstance(required, list):
        result["required"] = [item for item in required if item != "engine"]
        if not result["required"]:
            result.pop("required", None)
    return result


def add_engine_parameter(schema: dict[str, Any]) -> dict[str, Any]:
    """Return an optional engine selector while retaining the remote schema."""

    result = copy.deepcopy(schema)
    if result.get("type") not in (None, "object"):
        raise SchemaConflictError(
            "Cannot add the optional engine selector to a non-object tool schema"
        )
    result["type"] = "object"
    properties = result.setdefault("properties", {})
    if not isinstance(properties, dict):
        raise SchemaConflictError("Tool properties must be a JSON object")
    existing = properties.get("engine")
    expected = {
        "type": "string",
        "enum": ["latest", "146"],
        "description": (
            "Engine for this call. Omit to keep the current session engine or "
            "use the configured default."
        ),
    }
    if existing is not None and existing != expected:
        raise SchemaConflictError(
            "Upstream tool already defines an incompatible 'engine' parameter"
        )
    properties["engine"] = expected
    selector = {
        "type": "string", "minLength": 1,
        "description": (
            "Reuse an existing browser session_id from cloakbrowser_engines, even after "
            "MCP reconnects. Omit to use this connection's browser or the operator-pinned "
            "session for the engine. Unknown or closed targets fail without opening a browser."
        ),
    }
    if "browser_session_id" in properties and properties["browser_session_id"] != selector:
        raise SchemaConflictError("Upstream tool defines an incompatible 'browser_session_id' parameter")
    properties["browser_session_id"] = selector
    if "session_id" in properties and properties["session_id"] != selector:
        raise SchemaConflictError("Upstream tool defines an incompatible 'session_id' parameter")
    properties["session_id"] = copy.deepcopy(selector)
    required = result.get("required")
    if isinstance(required, list):
        result["required"] = [item for item in required if item not in {"engine", "browser_session_id", "session_id"}]
        if not result["required"]:
            result.pop("required", None)
    return result


def merge_tool_catalog(
    latest: list[UpstreamToolSpec], legacy: list[UpstreamToolSpec]
) -> dict[str, UpstreamToolSpec]:
    """Merge both catalogs and reject incompatible duplicate schemas."""

    by_engine = {
        "latest": {tool.name: tool for tool in latest},
        "146": {tool.name: tool for tool in legacy},
    }
    names = set(by_engine["latest"]) | set(by_engine["146"])
    merged: dict[str, UpstreamToolSpec] = {}
    for name in sorted(names):
        left = by_engine["latest"].get(name)
        right = by_engine["146"].get(name)
        if left and right:
            if _schema_without_engine(left.input_schema) != _schema_without_engine(
                right.input_schema
            ):
                raise SchemaConflictError(
                    f"Tool {name!r} has incompatible input schemas between engines"
                )
            if left.output_schema != right.output_schema:
                raise SchemaConflictError(
                    f"Tool {name!r} has incompatible output schemas between engines"
                )
            chosen = left
        else:
            chosen = left or right
        assert chosen is not None
        merged[name] = UpstreamToolSpec(
            name=name,
            description=chosen.description,
            input_schema=add_engine_parameter(chosen.input_schema),
            output_schema=chosen.output_schema,
            annotations=chosen.annotations,
            title=chosen.title,
            icons=chosen.icons,
            meta=chosen.meta,
        )
    return merged

