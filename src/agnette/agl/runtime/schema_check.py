"""Whether a JSON-shaped value satisfies the JSON Schema of an AgL type.

``jsonschema`` words what is wrong with a value, but takes longer to import than the rest
of the runtime. Almost every value is valid, which :func:`satisfies` finds out by itself:
it knows the keywords that :mod:`agnette.agl.type_derivation` emits, and no others.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal
from typing import cast

from agnette.util.decimal import narrows_to_int

type _Schema = Mapping[str, object]


class _Undecided(Exception):
    """The schema or the value is of a kind this module does not know."""


def satisfies(schema: _Schema, value: object) -> bool:
    """Whether *value* surely satisfies the whole *schema*.

    ``False`` if it does not, or if only ``jsonschema`` can tell.
    """
    try:
        return _satisfies(schema, value, cast(_Schema, schema.get("$defs", {})))
    except (_Undecided, RecursionError):
        return False


def _satisfies(schema: _Schema, value: object, defs: _Schema) -> bool:
    for keyword, operand in schema.items():
        match keyword:
            case "type":
                held = _is_type(value, cast(str, operand))
            case "$ref":
                name = cast(str, operand).removeprefix("#/$defs/")
                held = _satisfies(cast(_Schema, defs[name]), value, defs)
            case "const":
                held = _equals(value, operand)
            case "enum":
                held = any(_equals(value, member) for member in cast("list[object]", operand))
            case "oneOf":
                alternatives = cast("list[_Schema]", operand)
                held = sum(_satisfies(each, value, defs) for each in alternatives) == 1
            case "items":
                item = cast(_Schema, operand)
                held = not isinstance(value, list) or all(
                    _satisfies(item, element, defs) for element in cast("list[object]", value)
                )
            case "properties" | "additionalProperties" | "propertyNames" | "required":
                held = not isinstance(value, dict) or _holds_of_members(
                    keyword, operand, schema, cast("dict[str, object]", value), defs
                )
            case "pattern":
                held = (
                    not isinstance(value, str) or re.search(cast(str, operand), value) is not None
                )
            case "$defs" | "description":
                continue
            case _:
                raise _Undecided
        if not held:
            return False
    return True


def _holds_of_members(
    keyword: str, operand: object, schema: _Schema, value: dict[str, object], defs: _Schema
) -> bool:
    """Whether the object *value* satisfies *keyword*, one of *schema*'s about its members."""
    if keyword == "required":
        return all(name in value for name in cast("list[str]", operand))
    if keyword == "propertyNames":
        return all(_satisfies(cast(_Schema, operand), name, defs) for name in value)
    if keyword == "properties":
        return all(
            _satisfies(member, value[name], defs)
            for name, member in cast("Mapping[str, _Schema]", operand).items()
            if name in value
        )
    known = cast(_Schema, schema.get("properties", {}))
    others = [member for name, member in value.items() if name not in known]
    if operand is False:
        return not others
    return all(_satisfies(cast(_Schema, operand), member, defs) for member in others)


def _is_type(value: object, name: str) -> bool:
    if isinstance(value, float):
        # AgL reads every JSON number exactly.
        raise _Undecided
    match name:
        case "string":
            return isinstance(value, str)
        case "integer":
            if isinstance(value, Decimal):
                return narrows_to_int(value)
            return isinstance(value, int) and not isinstance(value, bool)
        case "number":
            return isinstance(value, (int, Decimal)) and not isinstance(value, bool)
        case "boolean":
            return isinstance(value, bool)
        case "array":
            return isinstance(value, list)
        case "object":
            return isinstance(value, dict)
        case "null":
            return value is None
        case _:
            raise _Undecided


def _equals(value: object, text: object) -> bool:
    """Whether *value* is the constant *text*; AgL's schemas have no other constants."""
    if not isinstance(text, str):
        raise _Undecided
    return value == text
