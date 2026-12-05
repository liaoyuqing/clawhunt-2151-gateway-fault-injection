from __future__ import annotations

import pytest

from gateway.schema_repair import SchemaRepairError, repair_to_schema

SCHEMA = {
    "type": "object",
    "required": ["summary", "risk_level", "tags"],
    "properties": {
        "summary": {"type": "string"},
        "risk_level": {"type": "integer"},
        "tags": {"type": "array", "items": {"type": "string"}},
    },
}


def test_repairs_fenced_json_with_trailing_comma_and_string_integer() -> None:
    raw = '```json\n{"summary": "虚构的会员活动排期复核", "risk_level": "3", "tags": ["排期"],}\n```'
    obj, repaired = repair_to_schema(raw, SCHEMA)
    assert repaired is True
    assert obj["risk_level"] == 3
    assert isinstance(obj["risk_level"], int)
    assert obj["tags"] == ["排期"]
    assert obj["summary"] == "虚构的会员活动排期复核"


def test_passthrough_valid_json_is_not_marked_repaired() -> None:
    raw = '{"summary": "ok", "risk_level": 2, "tags": ["a"]}'
    obj, repaired = repair_to_schema(raw, SCHEMA)
    assert repaired is False
    assert obj["risk_level"] == 2


def test_missing_required_fields_use_schema_defaults() -> None:
    obj, repaired = repair_to_schema('{"summary": "only summary"}', SCHEMA)
    assert repaired is True
    assert obj["tags"] == []
    assert obj["risk_level"] == 0


def test_nested_arrays_and_booleans_are_coerced() -> None:
    schema = {
        "type": "object",
        "required": ["enabled", "items"],
        "properties": {
            "enabled": {"type": "boolean"},
            "items": {
                "type": "array",
                "items": {"type": "object", "properties": {"count": {"type": "integer"}}},
            },
        },
    }
    obj, repaired = repair_to_schema('{"enabled": "true", "items": [{"count": "7"}]}', schema)
    assert repaired is True
    assert obj["enabled"] is True
    assert obj["items"][0]["count"] == 7


def test_prose_without_object_raises() -> None:
    with pytest.raises(SchemaRepairError):
        repair_to_schema("这不是 JSON，只是普通文本。", SCHEMA)


def test_truncated_json_raises() -> None:
    with pytest.raises(SchemaRepairError):
        repair_to_schema('{"summary": "cut off', SCHEMA)
