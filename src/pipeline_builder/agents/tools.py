"""Tool registry and strict argument validation.

A tool is a named, typed, read-only function over the investigation context unless marked
otherwise. Arguments arrive from the model as JSON and are checked against the tool's schema
before the handler runs: unknown keys, wrong types, out-of-range numbers, unknown table or
column names and over-long strings are refused with an error the model can read and correct.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pipeline_builder.llm.base import ToolSpec

MAX_OUTPUT_CHARS = 6_000
IDENT = r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"


class ToolArgumentError(ValueError):
    pass


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., dict[str, Any]]
    read_only: bool = True

    def spec(self) -> ToolSpec:
        return ToolSpec(self.name, self.description, self.parameters)


def obj(properties: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Strict-mode object schema: every property required, no extras (nullable = optional)."""
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def ident(description: str, nullable: bool = False) -> dict[str, Any]:
    t: Any = ["string", "null"] if nullable else "string"
    return {"type": t, "description": description, "pattern": IDENT, "maxLength": 64}


def text(description: str, max_len: int = 64, nullable: bool = False) -> dict[str, Any]:
    t: Any = ["string", "null"] if nullable else "string"
    return {"type": t, "description": description, "maxLength": max_len}


def strings(description: str, max_items: int, max_len: int = 40) -> dict[str, Any]:
    return {
        "type": "array",
        "description": description,
        "items": {"type": "string", "maxLength": max_len},
        "maxItems": max_items,
    }


def _check(value: Any, schema: dict[str, Any], path: str) -> None:
    if "anyOf" in schema:
        errors = []
        for option in schema["anyOf"]:
            try:
                _check(value, option, path)
                return
            except ToolArgumentError as exc:
                errors.append(str(exc))
        raise ToolArgumentError("; ".join(errors))
    types = schema.get("type")
    allowed = types if isinstance(types, list) else [types]
    if value is None:
        if "null" not in allowed:
            raise ToolArgumentError(f"{path} is required")
        return
    py: dict[str, type | tuple[type, ...]] = {
        "string": str,
        "integer": int,
        "number": (int, float),
        "boolean": bool,
        "array": list,
        "object": dict,
    }
    kinds = [str(k) for k in allowed if k != "null"]
    if not any(
        isinstance(value, py[k]) and not (k in ("integer", "number") and isinstance(value, bool))
        for k in kinds
    ):
        raise ToolArgumentError(f"{path} must be {' or '.join(kinds)}")
    if "enum" in schema and value not in schema["enum"]:
        raise ToolArgumentError(f"{path} must be one of {schema['enum']}")
    if isinstance(value, str):
        if len(value) > schema.get("maxLength", 200):
            raise ToolArgumentError(f"{path} is longer than {schema.get('maxLength', 200)} characters")
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            raise ToolArgumentError(f"{path} is not a plain identifier")
    if isinstance(value, int | float) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise ToolArgumentError(f"{path} must be >= {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise ToolArgumentError(f"{path} must be <= {schema['maximum']}")
    if isinstance(value, list):
        if len(value) > schema.get("maxItems", 20):
            raise ToolArgumentError(f"{path} has more than {schema.get('maxItems', 20)} items")
        for i, v in enumerate(value):
            _check(v, schema.get("items", {}), f"{path}[{i}]")
    if isinstance(value, dict):
        validate(value, schema, path)


def validate(args: Any, schema: dict[str, Any], path: str = "arguments") -> None:
    if not isinstance(args, dict):
        raise ToolArgumentError(f"{path} must be a JSON object")
    props = schema.get("properties", {})
    extra = set(args) - set(props)
    if extra and schema.get("additionalProperties") is False:
        raise ToolArgumentError(f"unexpected argument(s): {', '.join(sorted(extra))}")
    for key in schema.get("required", []):
        if key not in args:
            raise ToolArgumentError(f"missing argument: {key}")
    for key, value in args.items():
        if key in props:
            _check(value, props[key], f"{path}.{key}")


def parse_arguments(raw: str, tool: Tool) -> dict[str, Any]:
    if len(raw) > 4_000:
        raise ToolArgumentError("arguments are too long")
    try:
        args = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise ToolArgumentError(f"arguments are not valid JSON: {exc.msg}") from None
    validate(args, tool.parameters)
    return args


def bounded(result: dict[str, Any]) -> str:
    """Serialise a tool result, cutting list contents until it fits the size limit."""
    out = json.dumps(result, default=str)
    if len(out) <= MAX_OUTPUT_CHARS:
        return out
    trimmed = {k: (v[:10] if isinstance(v, list) else v) for k, v in result.items()}
    trimmed["truncated"] = True
    out = json.dumps(trimmed, default=str)
    return out[:MAX_OUTPUT_CHARS]


def signature(name: str, args: dict[str, Any]) -> str:
    return name + ":" + json.dumps(args, sort_keys=True)
