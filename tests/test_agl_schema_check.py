"""Values are checked against the JSON Schemas of AgL types as ``jsonschema`` checks them."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from jsonschema import Draft202012Validator, TypeChecker
from jsonschema.validators import extend

from agnette.agl.runtime.convert import schema_violations


def _object(properties: dict[str, object], *required: str) -> dict[str, object]:
    """The closed object schema of a record or an enum member."""
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(required),
        "properties": properties,
    }


_SCHEMAS: dict[str, dict[str, object]] = {
    "anything": {},
    "text": {"type": "string"},
    "int": {"type": "integer"},
    "decimal": {"type": "number"},
    "bool": {"type": "boolean"},
    "unit": {"type": "null"},
    "array": {"type": "array", "items": {"type": "integer"}},
    "text dict": {"type": "object", "additionalProperties": {"type": "integer"}},
    "number dict": {
        "type": "object",
        "propertyNames": {"pattern": "^-?[0-9]+$"},
        "additionalProperties": {},
    },
    "record": _object(
        {"name": {"type": "string", "description": "A name."}, "count": {"type": "integer"}},
        "name",
    ),
    "plain enum": {"enum": ["low", "high"]},
    "documented enum": {"oneOf": [{"const": "low", "description": "Low."}, {"const": "high"}]},
    "enum": {
        "oneOf": [
            _object({"$case": {"const": "Some"}, "value": {"type": "integer"}}, "$case", "value"),
            _object({"$case": {"const": "None"}}, "$case"),
        ]
    },
    "recursive": {
        "$ref": "#/$defs/Tree",
        "$defs": {
            "Tree": _object(
                {"children": {"type": "array", "items": {"$ref": "#/$defs/Tree"}}}, "children"
            )
        },
    },
    # No AgL type has these.
    "two forms at once": {"oneOf": [{"type": "integer"}, {"type": "number"}]},
    "another pattern": {"pattern": "^l"},
    "another constant": {"const": 1},
    "several types": {"type": ["integer", "string"]},
    "another keyword": {"type": "integer", "minimum": 3},
}
_VALUES: tuple[object, ...] = (
    None,
    True,
    1,
    3,
    2.0,
    2.5,
    Decimal("1.5"),
    Decimal("2.0"),
    "",
    "low",
    "7",
    [],
    [1, Decimal("2.0")],
    [1, "2"],
    {},
    {"1": 1},
    {"x": 1},
    {"x": "1"},
    {"name": "a"},
    {"name": "a", "count": 2},
    {"name": "a", "count": "2"},
    {"name": "a", "other": 2},
    {"$case": "Some", "value": 1},
    {"$case": "Some"},
    {"$case": "None"},
    {"$case": "None", "value": 1},
    {"$case": "Other"},
    {"children": []},
    {"children": [{"children": []}, {"children": [{"children": []}]}]},
    {"children": [{"children": [1]}]},
)


def _is_integral(checker: TypeChecker, value: object) -> bool:
    return (
        isinstance(value, (int, float, Decimal))
        and not isinstance(value, bool)
        and value == int(value)
    )


@pytest.mark.parametrize("name", _SCHEMAS)
def test_a_value_has_the_violations_that_jsonschema_finds(name: str) -> None:
    schema = _SCHEMAS[name]
    checker = Draft202012Validator.TYPE_CHECKER.redefine("integer", _is_integral)
    reference = extend(Draft202012Validator, type_checker=checker)(schema)

    for value in _VALUES:
        found = [error.message for error in schema_violations(json.dumps(schema), value)]
        assert found == [error.message for error in reference.iter_errors(value)], value
