"""Strict-parse primitives and the typeless decode walk for AgL.

This module is the canonical home for the reusable building blocks shared by
the cast path (``as`` / ``as?`` operators), the agent/exec output codec, and
host parameter decoding:

- :exc:`StrictJsonParseError` — raised by :func:`parse_json_strict` on any
  malformed or non-conforming input.
- :func:`parse_json_strict` — strict ``json.loads`` with exact decimal
  numbers that rejects non-standard constants (``NaN`` / ``Infinity`` /
  ``-Infinity``) even when nested inside containers, and any number no
  decimal can hold.
  Also rejects any trailing/leading non-whitespace and a lone surrogate
  escape.  Returns the raw parsed Python object.
- :func:`schema_violations` — what is wrong with a value under a JSON Schema,
  read as Draft 2020-12 with a Decimal-aware ``integer`` check.
- :func:`validation_message` — word a jsonschema error for users, free of
  Python reprs; :func:`json_path` — the ``$.field[0]`` spelling of its path.
- :func:`decode_value` / :func:`_decode_scalar` — the typeless
  ``DecodeSchema``-driven decode walk.  The single decode path shared by
  casts, the agent/exec codec, and host param decoding.  Raises ``ValueError``
  on any type mismatch; callers convert this into domain errors.  A
  ``RefDecode`` node is resolved through a *defs* mapping threaded alongside
  the walk (see :func:`decode_value`'s *defs* parameter) — the runtime mirror
  of a JSON Schema ``$ref``/``$defs`` pair for a recursive type.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from decimal import Decimal, DecimalException
from types import MappingProxyType
from typing import TYPE_CHECKING, assert_never, cast

from agnette.agl.ir.contracts import (
    ArrayDecode,
    DecodeSchema,
    DictDecode,
    DictKeyForm,
    EnumDecode,
    RecordDecode,
    RefDecode,
    ScalarDecode,
    ScalarKind,
    VariantDecode,
    is_plain_enum,
    resolve_schema_ref,
)
from agnette.agl.ir.ids import NominalId
from agnette.agl.runtime.schema_check import satisfies
from agnette.agl.runtime.serialize import JsonShaped, dumps_exact
from agnette.agl.runtime.slot_reading import ReadValue, RefusedText, SlotText
from agnette.agl.self_validation import self_validation_enabled
from agnette.agl.semantics.arithmetic import checked_decimal
from agnette.agl.semantics.values import (
    ArrayValue,
    BoolValue,
    DecimalValue,
    DictValue,
    IntValue,
    JsonValue,
    RecordValue,
    TextValue,
    Value,
)
from agnette.util.decimal import (
    JSON_NUMBER_TEXT_PATTERN,
    integral_to_int,
    narrows_to_int,
    parse_json_decimal,
)
from agnette.util.text import bounded, name_clause, quoted
from agnette.util.unicode import loads_exact_json

if TYPE_CHECKING:
    from jsonschema import TypeChecker
    from jsonschema import ValidationError as JsonschemaValidationError
    from jsonschema.protocols import Validator

# ---------------------------------------------------------------------------
# Internal exceptions
# ---------------------------------------------------------------------------


class StrictJsonParseError(Exception):
    """Raised by :func:`parse_json_strict` when input is not a single valid JSON value.

    Covers:
    - Malformed JSON (syntax errors).
    - A duplicate object member name.
    - Non-standard constants: ``NaN``, ``Infinity``, ``-Infinity`` (including
      when nested inside containers such as ``[NaN]`` or ``{"x": Infinity}``).
    - A number no decimal can hold.
    - Trailing or leading non-whitespace beyond the JSON value.
    - Empty / whitespace-only input.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class JsonNumberRangeError(StrictJsonParseError):
    """The JSON text holds a number no decimal can hold."""


# ---------------------------------------------------------------------------
# The AgL validator — Draft 2020-12 with a Decimal-aware "integer" type check
# ---------------------------------------------------------------------------


_VALIDATOR_CLASS: type[Validator] | None = None


def _validator_class() -> type[Validator]:
    """Return the Draft 2020-12 validator class that words every schema violation.

    Built on first use, so a run that meets no invalid value never imports
    ``jsonschema``: it and its dependencies cost more to import than every
    other third-party package the runtime loads put together.

    Its ``integer`` check also accepts an integral ``Decimal``: a wire number
    written with a fraction or exponent parses as ``Decimal``
    (:func:`~agnette.util.decimal.parse_json_decimal`), and an ``int`` target
    accepts it when it narrows (:func:`~agnette.util.decimal.narrows_to_int`), as
    ``decimal as int`` would (:func:`_decode_scalar` then narrows it).
    Everything else uses the base Draft 2020-12 check; ``bool`` is never
    accepted.
    """
    global _VALIDATOR_CLASS
    if _VALIDATOR_CLASS is None:
        from jsonschema import Draft202012Validator
        from jsonschema.validators import extend

        base = Draft202012Validator.TYPE_CHECKER

        def is_integer_or_integral_decimal(checker: TypeChecker, instance: object) -> bool:
            if isinstance(instance, Decimal):
                return narrows_to_int(instance)
            return base.is_type(instance, "integer")

        _VALIDATOR_CLASS = extend(
            Draft202012Validator,
            type_checker=base.redefine("integer", is_integer_or_integral_decimal),
        )
    return _VALIDATOR_CLASS


_SCHEMA_CACHE: dict[str, dict[str, object]] = {}
_VALIDATOR_CACHE: dict[str, Validator] = {}


def schema_violations(json_schema: str, value: object) -> Iterable[JsonschemaValidationError]:
    """Return how the JSON-shaped *value* violates *json_schema*, serialized; empty if valid.

    Shared by casts, the agent/exec codec and host param decoding. Each schema is
    parsed, and its validator built, once.
    """
    schema = _SCHEMA_CACHE.get(json_schema)
    if schema is None:
        schema = _SCHEMA_CACHE[json_schema] = cast("dict[str, object]", json.loads(json_schema))
    if satisfies(schema, value):
        assert not self_validation_enabled() or not any(_violations(json_schema, schema, value))
        return ()
    return _violations(json_schema, schema, value)


def _violations(
    json_schema: str, schema: dict[str, object], value: object
) -> Iterable[JsonschemaValidationError]:
    validator = _VALIDATOR_CACHE.get(json_schema)
    if validator is None:
        validator = _VALIDATOR_CACHE[json_schema] = _validator_class()(schema)
    return validator.iter_errors(value)


# ---------------------------------------------------------------------------
# parse_json_strict
# ---------------------------------------------------------------------------


def parse_json_strict(text: str) -> object:
    """Parse *text* as a single strict JSON value.

    Rules:
    - Leading and trailing whitespace are ignored (as per JSON specification).
    - Exactly one JSON value must be present — no trailing junk.
    - Non-standard constants ``NaN``, ``Infinity``, and ``-Infinity`` are
      rejected even when nested inside containers (e.g. ``[NaN]``,
      ``{"x": Infinity}``).  They are not valid JSON.
    - Floating-point numbers are parsed as :class:`decimal.Decimal` (never
      ``float``), preserving exact precision; one no decimal can hold
      (``1e99999999999999999999``) is rejected.
    - A duplicate object member name is rejected.
    - A ``\\uD8xx``/``\\uDCxx`` escape that does not combine with an adjacent
      partner into one scalar character is rejected.

    :returns: The parsed Python object (``dict``, ``list``, ``str``, ``int``,
              :class:`decimal.Decimal`, ``bool``, or ``None``).
    :raises StrictJsonParseError: On any malformed or non-conforming input;
        :exc:`JsonNumberRangeError` for a number no decimal can hold.
    """
    stripped = text.strip()
    if not stripped:
        raise StrictJsonParseError("Empty input: no JSON value found")

    try:
        # json.JSONDecoder.decode (used by json.loads) calls raw_decode and then
        # verifies that only whitespace follows the first value — so trailing junk
        # such as "42 extra" is already rejected with JSONDecodeError.
        obj = loads_exact_json(stripped)
    except ValueError as exc:
        # ``parse_json_decimal`` chains the decimal failure of an exponent it cannot hold.
        if isinstance(exc.__cause__, DecimalException):
            raise JsonNumberRangeError("number is outside the decimal range") from exc
        raise StrictJsonParseError(f"JSON parse error: {exc}") from exc

    return obj


# ---------------------------------------------------------------------------
# validation_message / json_path
# ---------------------------------------------------------------------------

#: Characters of an offending JSON value a validation message quotes.
_INSTANCE_LIMIT = 80


def json_path(elements: Iterable[object]) -> str:
    """Spell jsonschema path *elements* as ``$.field[0]``; ``$`` is the whole value."""
    return "$" + "".join(f".{p}" if isinstance(p, str) else f"[{p}]" for p in elements)


def json_excerpt(instance: object) -> str:
    """Return the JSON-shaped *instance* as bounded one-line JSON text.

    A non-finite decimal, or host data with no JSON form (a TOML date), is
    spelled as itself; a value too deeply nested to spell is only said to be so.
    """
    if isinstance(instance, Decimal) and not instance.is_finite():
        return str(instance)
    try:
        text = dumps_exact(cast(JsonShaped, instance), indent=None)
    except TypeError:
        text = str(instance)
    except RecursionError:
        text = "<nested too deeply>"
    return bounded(text, limit=_INSTANCE_LIMIT)


def _mismatch(expected: str, obj: object) -> ValueError:
    """The decode failure of JSON-shaped *obj* where *expected* was wanted."""
    return ValueError(with_refusal(f"expected {expected}, got {json_excerpt(obj)}", obj))


def with_refusal(message: str, obj: object) -> str:
    """Add to *message*, the failure of *obj*, why a slot's ``parse`` refused it, if it did."""
    return f"{message} ({obj.reason})" if isinstance(obj, RefusedText) else message


def enum_member_mismatch(schema: EnumDecode, instance: object) -> str:
    """Say that *instance* names no member of the enum *schema*, listing its members."""
    members = ", ".join(v.json_name for v in schema.variants)
    return (
        f"expected a member of enum {quoted(schema.display_name)} ({members}), "
        f"got {json_excerpt(instance)}"
    )


def _schema_fields(error: JsonschemaValidationError) -> tuple[str, ...]:
    """The fields of the object the schema *error* violates describes; empty if it names none."""
    return tuple(cast("dict[str, dict[str, object]]", error.schema).get("properties", {}))


def unknown_fields(obj: Mapping[str, object], known: Collection[str]) -> str:
    """Say which fields of *obj* are not among the *known* ones, and which are."""
    unknown = [key for key in obj if key not in known]
    several = len(unknown) > 1
    # Only a lone unknown field is matched to a similar name.
    clause = name_clause("" if several else unknown[0], known, "known fields")
    names = f"unknown field{'s' if several else ''} {', '.join(map(quoted, unknown))}"
    return f"{names} ({clause})" if clause else names


def validation_message(error: JsonschemaValidationError) -> str:
    """Word one jsonschema *error* as expected-then-got, without Python reprs.

    jsonschema's own messages embed the ``repr`` of the offending instance
    (``Decimal('3.5')``, ``{'a': 1}``, ``None``). A ``type``, ``enum``,
    ``oneOf``/``anyOf`` or field-name failure is reworded, an instance as JSON text; any
    other message is kept, with ``Decimal(...)`` reprs reduced to the number.
    """
    validator = cast("str | None", error.validator)
    expected: object = error.validator_value
    if validator == "type":
        names = [expected] if isinstance(expected, str) else cast("list[str]", expected)
        fields = _schema_fields(error)
        shape = f" with fields {', '.join(map(quoted, fields))}" if fields else ""
        return f"expected {' or '.join(names)}{shape}, got {json_excerpt(error.instance)}"
    if validator == "additionalProperties" and expected is False:
        fields = _schema_fields(error)
        return unknown_fields(cast("dict[str, object]", error.instance), fields)
    if validator == "enum":
        members = ", ".join(json_excerpt(member) for member in cast("list[object]", expected))
        return f"expected one of {members}, got {json_excerpt(error.instance)}"
    if validator == "const":
        return f"expected {json_excerpt(expected)}, got {json_excerpt(error.instance)}"
    if validator in ("oneOf", "anyOf"):
        return f"{json_excerpt(error.instance)} matches none of the accepted forms"
    if validator == "pattern" and expected == JSON_NUMBER_TEXT_PATTERN:
        return f"expected number text as a dict key, got {json_excerpt(error.instance)}"
    return re.sub(r"Decimal\('([^']*)'\)", r"\1", error.message)


# ---------------------------------------------------------------------------
# decode_value / _decode_scalar — the typeless DecodeSchema-driven decode walk
# ---------------------------------------------------------------------------

#: Shared empty *defs* mapping — the default for a non-recursive decode walk
#: (no ``RefDecode`` node can occur, so no ``$defs`` table is needed).
_EMPTY_DEFS: Mapping[str, DecodeSchema] = MappingProxyType({})

#: Resolves one omitted defaulted field's value at decode time. An ordinary
#: program's own default resolves from the declaring nominal's real,
#: fully-linked descriptor (``IrInterpreter.default_for_field`` is the
#: canonical implementation). A reserved record decoded before any program
#: exists (a host engine setting from a CLI flag or config entry) instead
#: resolves from its host-side constant in
#: ``semantics.type_table.RESERVED_FIELD_DEFAULT_VALUES``
#: (``semantics.type_table.reserved_field_default``, wrapped by
#: ``runtime.engine_config``'s own resolver) — no evaluator is reachable
#: there. ``None``: a defaulted-but-omitted field
#: then reports the ordinary "missing field" error, same as an undefaulted one.
DefaultResolver = Callable[[NominalId, int], Value]


def decode_value(
    schema: DecodeSchema,
    obj: object,
    defs: Mapping[str, DecodeSchema] = _EMPTY_DEFS,
    *,
    default_resolver: DefaultResolver | None = None,
    exact: bool = False,
) -> Value:
    """Construct a typed ``Value`` from JSON-shaped *obj* per *schema*.

    The typeless ``DecodeSchema``-driven decode walk shared by the cast path
    (``as`` / ``as?``), the agent/exec output codec, and host param decoding.
    Raises ``ValueError`` on any type mismatch; callers convert this into the
    appropriate domain error (``AglCastConversion``, ``ValidationError``, etc.).
    A record/enum-variant field missing from *obj* fills from *default_resolver*
    when its ``default_index`` is set and a resolver is given; otherwise it
    raises the ordinary missing-field error (see *default_resolver*'s own
    docstring). With *exact*, an object with a key no field has is a mismatch too.

    *defs* resolves ``RefDecode`` nodes for a recursive target type — the
    ``$defs`` table built alongside *schema* by ``type_derivation.derive_schema_and_decode``
    (via ``derive_descriptor``; see ``DecodePlan``); empty for a non-recursive *schema*,
    which then never contains a ``RefDecode`` node. Ref resolution follows chains until a
    non-ref body is reached, then decodes that body: a well-formed plan's keys
    always match its own ``RefDecode`` occurrences one-to-one and always name
    real, eventually non-ref bodies.
    """
    if isinstance(obj, ReadValue):
        return obj.value
    if isinstance(obj, SlotText):
        # A shape check: a planned slot accepts any text (see ``runtime.slot_reading``).
        return TextValue(obj.text)
    match schema:
        case RefDecode():
            resolved = resolve_decode(schema, defs)
            return decode_value(resolved, obj, defs, default_resolver=default_resolver, exact=exact)
        case ScalarDecode(kind=kind):
            return _decode_scalar(kind, obj)
        case ArrayDecode(elem=elem):
            if not isinstance(obj, list):
                raise _mismatch("array", obj)
            return ArrayValue(
                [
                    decode_value(elem, e, defs, default_resolver=default_resolver, exact=exact)
                    for e in obj
                ]
            )
        case DictDecode(key_form=key_form, key=key_schema, value=value_schema):
            return _decode_dict(
                key_form,
                key_schema,
                value_schema,
                obj,
                defs,
                default_resolver=default_resolver,
                exact=exact,
            )
        case RecordDecode(nominal=nominal, fields=fields):
            if not isinstance(obj, dict):
                raise _mismatch("object", obj)
            if exact:
                _refuse_unknown_keys(obj, (f.json_name for f in fields))
            record_fields: dict[str, Value] = {}
            for rfield in fields:
                if rfield.json_name not in obj:
                    if rfield.default_index is None or default_resolver is None:
                        raise ValueError(f"missing field {quoted(rfield.json_name)}")
                    record_fields[rfield.name] = default_resolver(nominal, rfield.default_index)
                    continue
                record_fields[rfield.name] = decode_value(
                    rfield.schema,
                    obj[rfield.json_name],
                    defs,
                    default_resolver=default_resolver,
                    exact=exact,
                )
            return RecordValue(nominal=nominal, fields=record_fields)
        case EnumDecode():
            if is_plain_enum(schema):
                return RecordValue(nominal=_enum_variant(schema, obj).nominal, fields={})
            if not isinstance(obj, dict):
                raise _mismatch(
                    f"an object naming a member of enum {quoted(schema.display_name)}", obj
                )
            case_val = obj.get("$case")
            if not isinstance(case_val, str):
                raise ValueError(
                    'object has no text "$case" naming a member of enum '
                    f"{quoted(schema.display_name)}"
                )
            variant = _enum_variant(schema, case_val)
            if exact:
                _refuse_unknown_keys(obj, ("$case", *(f.json_name for f in variant.fields)))
            payload: dict[str, Value] = {}
            for vfield in variant.fields:
                if vfield.json_name not in obj:
                    if vfield.default_index is None or default_resolver is None:
                        raise ValueError(
                            f"enum member {quoted(case_val)} is missing field "
                            f"{quoted(vfield.json_name)}"
                        )
                    payload[vfield.name] = default_resolver(variant.nominal, vfield.default_index)
                    continue
                payload[vfield.name] = decode_value(
                    vfield.schema,
                    obj[vfield.json_name],
                    defs,
                    default_resolver=default_resolver,
                    exact=exact,
                )
            return RecordValue(nominal=variant.nominal, fields=payload)
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


def _refuse_unknown_keys(obj: Mapping[str, object], known: Iterable[str]) -> None:
    names = tuple(known)
    if not obj.keys() <= frozenset(names):
        raise ValueError(unknown_fields(obj, names))


def _decode_dict(
    key_form: DictKeyForm,
    key_schema: DecodeSchema,
    value_schema: DecodeSchema,
    obj: object,
    defs: Mapping[str, DecodeSchema],
    *,
    default_resolver: DefaultResolver | None,
    exact: bool,
) -> DictValue:
    """Decode a dict from the wire shape *key_form* names.

    Two wire keys decoding to equal AgL keys raise ``ValueError``, like any
    other malformed input.
    """
    result = DictValue()
    pairs: Iterable[tuple[object, object]]
    if key_form is DictKeyForm.ENTRIES:
        if not isinstance(obj, list):
            raise _mismatch("an array of dict entries", obj)
        entries: list[tuple[object, object]] = []
        for entry in obj:
            if not isinstance(entry, dict) or "key" not in entry or "value" not in entry:
                raise _mismatch('a dict entry object with "key" and "value"', entry)
            if exact:
                _refuse_unknown_keys(entry, ("key", "value"))
            entries.append((entry["key"], entry["value"]))
        pairs = entries
    else:
        if not isinstance(obj, dict):
            raise _mismatch("object", obj)
        pairs = obj.items()
    stringified_kind = (
        _stringified_scalar_kind(key_schema, defs)
        if key_form is DictKeyForm.OBJECT_STRINGIFIED
        else None
    )
    for wire_key, wire_value in pairs:
        if key_form is DictKeyForm.OBJECT_STRINGIFIED and not isinstance(wire_key, SlotText):
            wire_key = _stringified_key_json(stringified_kind, wire_key)
        key = decode_value(
            key_schema, wire_key, defs, default_resolver=default_resolver, exact=exact
        )
        value = decode_value(
            value_schema, wire_value, defs, default_resolver=default_resolver, exact=exact
        )
        if not _has_unread_slot(wire_key) and not result.insert(key, value):
            raise ValueError(f"duplicate dict key {json_excerpt(wire_key)}")
    return result


def _has_unread_slot(obj: object) -> bool:
    """Whether a shape-probe key still contains a parser's unread text."""
    if isinstance(obj, SlotText):
        return True
    if isinstance(obj, list):
        return any(_has_unread_slot(item) for item in obj)
    if isinstance(obj, dict):
        return any(_has_unread_slot(k) or _has_unread_slot(v) for k, v in obj.items())
    return False


def _stringified_scalar_kind(
    key_schema: DecodeSchema, defs: Mapping[str, DecodeSchema]
) -> ScalarKind | None:
    resolved = resolve_decode(key_schema, defs)
    return resolved.kind if isinstance(resolved, ScalarDecode) else None


def _stringified_key_json(kind: ScalarKind | None, text: object) -> object:
    """Return the JSON scalar a stringified object key's *text* stands for.

    Number text (int and decimal keys) and ``true``/``false`` (bool keys) parse
    to their JSON value, which the ordinary scalar decode then judges; an enum
    key's text (*kind* ``None``) is its tag and stays text.
    """
    if not isinstance(text, str):
        raise _mismatch("a text dict key", text)
    if kind is None:
        return text
    if kind is ScalarKind.BOOL:
        if text not in ("true", "false"):
            raise _mismatch('"true" or "false" as a bool dict key', text)
        return text == "true"
    if re.fullmatch(JSON_NUMBER_TEXT_PATTERN, text) is None:
        raise _mismatch("number text as a dict key", text)
    try:
        if text.lstrip("-").isdigit():
            return int(text)
        return parse_json_decimal(text)
    except ValueError as exc:
        raise ValueError(f"unrepresentable number as a dict key: {json_excerpt(text)}") from exc


def _enum_variant(schema: EnumDecode, tag: object) -> VariantDecode:
    """Return *schema*'s member whose JSON tag is *tag*."""
    variant = find_enum_variant(schema, tag)
    if variant is None:
        raise ValueError(enum_member_mismatch(schema, tag))
    return variant


def find_enum_variant(schema: EnumDecode, tag: object) -> VariantDecode | None:
    """Return the first member with JSON tag *tag*, if any."""
    return next((v for v in schema.variants if v.json_name == tag), None)


#: A ``DecodeSchema`` known not to be a ``RefDecode`` -- what :func:`resolve_decode` returns.
type ResolvedDecode = ScalarDecode | ArrayDecode | DictDecode | RecordDecode | EnumDecode


def resolve_decode(schema: DecodeSchema, defs: Mapping[str, DecodeSchema]) -> ResolvedDecode:
    """Follow ``RefDecode`` nodes through *defs* to the first non-ref body."""
    if not isinstance(schema, RefDecode):
        return schema
    return cast(
        ResolvedDecode,
        resolve_schema_ref(
            schema.key, defs, lambda body: body.key if isinstance(body, RefDecode) else None
        ),
    )


def _decode_scalar(kind: ScalarKind, obj: object) -> Value:
    """Decode a JSON scalar into the matching leaf ``Value``."""
    match kind:
        case ScalarKind.TEXT:
            if isinstance(obj, str):
                # Without the subclass marking how a slot's text was read.
                return TextValue(str(obj))
            raise _mismatch("string", obj)
        case ScalarKind.INT:
            if isinstance(obj, bool):
                raise _mismatch("integer", obj)
            if isinstance(obj, int):
                return IntValue(obj)
            if isinstance(obj, Decimal) and narrows_to_int(obj):
                return IntValue(integral_to_int(obj))
            raise _mismatch("integer", obj)
        case ScalarKind.DECIMAL:
            if isinstance(obj, bool):
                raise _mismatch("number", obj)
            if isinstance(obj, (Decimal, int)):
                return DecimalValue(checked_decimal(obj))
            raise _mismatch("number", obj)
        case ScalarKind.BOOL:
            if isinstance(obj, bool):
                return BoolValue(obj)
            raise _mismatch("boolean", obj)
        case ScalarKind.JSON:
            return JsonValue(str(obj) if isinstance(obj, RefusedText) else obj)
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)
