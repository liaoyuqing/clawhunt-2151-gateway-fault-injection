from __future__ import annotations

import json
import re
from typing import Any

FENCE_RE = re.compile(r"^\s*\x60{3}(?:json|JSON)?\s*(.*?)\s*\x60{3}\s*$", re.DOTALL)
TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")


class SchemaRepairError(ValueError):
    """Raised when upstream content cannot be coerced into the requested schema."""


DEFAULTS: dict[str, Any] = {
    "string": "",
    "integer": 0,
    "number": 0.0,
    "boolean": False,
    "array": [],
    "object": {},
    "null": None,
}


def strip_fence(text: str) -> str:
    match = FENCE_RE.match(text)
    if match:
        return match.group(1).strip()
    return text.strip()


def remove_trailing_commas(text: str) -> str:
    return TRAILING_COMMA_RE.sub(r"\1", text)


def extract_object(text: str) -> str:
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise SchemaRepairError("no JSON object found in content")
    return text[start : end + 1]


def _default_for(schema: dict[str, Any]) -> Any:
    if "default" in schema:
        return schema["default"]
    if "enum" in schema and schema["enum"]:
        return schema["enum"][0]
    return DEFAULTS.get(schema.get("type", "null"))


def coerce_value(value: Any, schema: dict[str, Any], path: str = "$") -> tuple[Any, bool]:
    """Coerce one JSON value to the declared type; returns (value, changed)."""
    expected = schema.get("type")
    if expected is None:
        return value, False
    if expected == "integer":
        if isinstance(value, bool):
            raise SchemaRepairError(f"{path}: boolean is not an integer")
        if isinstance(value, int):
            return value, False
        if isinstance(value, float) and value.is_integer():
            return int(value), True
        if isinstance(value, str):
            try:
                return int(value.strip()), True
            except ValueError as exc:
                raise SchemaRepairError(f"{path}: {value!r} is not an integer") from exc
        raise SchemaRepairError(f"{path}: cannot coerce {type(value).__name__} to integer")
    if expected == "number":
        if isinstance(value, bool):
            raise SchemaRepairError(f"{path}: boolean is not a number")
        if isinstance(value, (int, float)):
            return float(value), not isinstance(value, float)
        if isinstance(value, str):
            try:
                return float(value.strip()), True
            except ValueError as exc:
                raise SchemaRepairError(f"{path}: {value!r} is not a number") from exc
        raise SchemaRepairError(f"{path}: cannot coerce {type(value).__name__} to number")
    if expected == "string":
        if isinstance(value, str):
            return value, False
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value), True
        raise SchemaRepairError(f"{path}: cannot coerce {type(value).__name__} to string")
    if expected == "boolean":
        if isinstance(value, bool):
            return value, False
        if isinstance(value, str) and value.lower() in {"true", "false"}:
            return value.lower() == "true", True
        raise SchemaRepairError(f"{path}: cannot coerce {value!r} to boolean")
    if expected == "array":
        if not isinstance(value, list):
            raise SchemaRepairError(f"{path}: expected array, got {type(value).__name__}")
        items = schema.get("items") or {}
        changed = False
        out = []
        for index, item in enumerate(value):
            coerced, item_changed = coerce_value(item, items, f"{path}[{index}]")
            out.append(coerced)
            changed = changed or item_changed
        return out, changed
    if expected == "object":
        if not isinstance(value, dict):
            raise SchemaRepairError(f"{path}: expected object, got {type(value).__name__}")
        return coerce_object(value, schema, path)
    return value, False


def coerce_object(obj: dict[str, Any], schema: dict[str, Any], path: str = "$") -> tuple[dict[str, Any], bool]:
    changed = False
    properties = schema.get("properties") or {}
    for name in schema.get("required", []):
        if name not in obj:
            obj[name] = _default_for(properties.get(name, {}))
            changed = True
    for name, subschema in properties.items():
        if name in obj:
            obj[name], item_changed = coerce_value(obj[name], subschema, f"{path}.{name}")
            changed = changed or item_changed
    return obj, changed


def repair_to_schema(content: str, schema: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
    """Parse and repair model output; returns (object, was_repaired)."""
    if not isinstance(content, str) or not content.strip():
        raise SchemaRepairError("empty content")
    candidates = [
        content.strip(),
        strip_fence(content),
        remove_trailing_commas(strip_fence(content)),
        remove_trailing_commas(content),
    ]
    try:
        candidates.append(extract_object(strip_fence(content)))
    except SchemaRepairError:
        pass
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            raise SchemaRepairError("top-level JSON value is not an object")
        repaired = candidate != content.strip()
        if schema:
            parsed, coerced = coerce_object(parsed, schema)
            repaired = repaired or coerced
            if schema.get("required"):
                missing = [name for name in schema["required"] if name not in parsed]
                if missing:
                    raise SchemaRepairError(f"missing required keys: {missing}")
        return parsed, repaired
    raise SchemaRepairError("content is not parseable JSON after repair attempts")
