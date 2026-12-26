"""Frontend-free cast/conversion executor for the AgL IR evaluator.

``run_convert`` executes an ``IrConvert``'s typeless total conversion and
``run_decode`` an ``IrDecode``'s decode against a runtime ``Value``, reading the
decode recipe from the target type descriptor; each returns the converted ``Value``.
``read_derived`` is the derived ``parse``.
On an expected decode failure they raise the module-private ``AglCastConversion``
sentinel carrying the reason only; the caller, which names the cast and renders its value,
makes it the appropriate ``CastError`` / ``ValueParseError`` / ``Option::None``.
``WIDEN_INT_TO_DECIMAL`` instead raises ``AglArithmeticSignal`` when the int is too large for
the pinned decimal context (see ``semantics.arithmetic.int_to_decimal``); the caller converts it
to the catchable ``ArithmeticError``.

It reuses the existing runtime leaf primitives (rendering, JSON serialization,
the host text/value-syntax decode boundary, JSON-Schema validation, and the
typeless ``decode_value`` decode walk) rather than reimplementing them.

Imports: stdlib + ``agnette.agl.semantics.values`` + ``agnette.agl.semantics.arithmetic``
+ ``agnette.agl.ir`` contracts + ``agnette.agl.runtime`` leaf helpers (including the
host text/value-syntax decode boundary).  No ``syntax`` / ``scope`` /
``typecheck`` imports are permitted here.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import assert_never, cast

from agnette.agl.ir.contracts import (
    ConversionFailureMode,
    ConversionStrategy,
    DecodeRecipe,
    DecodeSource,
    EncodePlan,
    JsonEncoding,
    ScalarDecode,
    ScalarKind,
    TypeDescriptor,
)
from agnette.agl.ir.nodes import IrConvert, IrDecode
from agnette.agl.ir.program import ValueDescriptors
from agnette.agl.ir.type_terms import ScalarKind as TermScalarKind
from agnette.agl.ir.type_terms import ScalarTerm, UnitTerm
from agnette.agl.runtime.codec import classify_violations, violations_summary
from agnette.agl.runtime.convert import DefaultResolver, decode_value, validator_for_schema
from agnette.agl.runtime.serialize import encode_value
from agnette.agl.runtime.slot_reading import PlanCursor, wire_value
from agnette.agl.runtime.value_decode import host_param_text_to_json, host_text_to_json
from agnette.agl.semantics.arithmetic import int_to_decimal
from agnette.agl.semantics.values import (
    UNIT_VALUE,
    DecimalValue,
    IntValue,
    JsonValue,
    TextValue,
    Value,
)

__all__ = [
    "AglCastConversion",
    "AglFinalCastConversion",
    "decode_wire",
    "narrow_decimal",
    "read_derived",
    "run_convert",
    "run_decode",
    "run_encode",
    "widen_int",
]

#: Decode recipe of ``int``, which a ``decimal`` narrowing validates against.
_INT_RECIPE = DecodeRecipe(
    json_schema='{"type": "integer"}', decode=ScalarDecode(ScalarKind.INT), defs=()
)


class AglCastConversion(Exception):
    """Sentinel: a fallible cast conversion failed for an expected reason.

    Carries the reason, a clause the evaluator appends to the cast it names.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class AglFinalCastConversion(AglCastConversion):
    """A failed reading that no other reading of the same text may replace."""


def run_convert(
    node: IrConvert,
    value: Value,
    descriptors: ValueDescriptors,
    *,
    default_resolver: DefaultResolver,
    render: Callable[[Value], str],
) -> Value:
    """Execute *node*'s total conversion against *value*, rendering to text by *render*.

    ``NARROW_DECIMAL_TO_INT`` raises ``AglCastConversion`` for a non-integral or oversized
    decimal, ``WIDEN_INT_TO_DECIMAL`` ``AglArithmeticSignal`` for an over-large int, and
    an ``as json`` encode propagates the serializer's own
    ``AglCyclicValue``/``AglNonDataValue`` sentinels, for the caller to map.
    """
    conversion = node.conversion
    if isinstance(conversion, JsonEncoding):
        return run_encode(EncodePlan(conversion.encode, conversion.definitions), value, descriptors)
    match conversion:
        case ConversionStrategy.NOOP:
            return value
        case ConversionStrategy.WIDEN_INT_TO_DECIMAL:
            return widen_int(value)
        case ConversionStrategy.NARROW_DECIMAL_TO_INT:
            return narrow_decimal(value, default_resolver=default_resolver)
        case ConversionStrategy.RENDER_TO_TEXT:
            return TextValue(value.value if isinstance(value, TextValue) else render(value))
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


def widen_int(value: Value) -> DecimalValue:
    """Widen an ``int``, raising ``AglArithmeticSignal`` if it is too large."""
    return DecimalValue(int_to_decimal(cast(IntValue, value).value))


def narrow_decimal(value: Value, *, default_resolver: DefaultResolver) -> Value:
    """Narrow a ``decimal`` to ``int``; raise ``AglCastConversion`` if it is none."""
    return _decode_from_json(_INT_RECIPE, cast(DecimalValue, value).value, default_resolver)


def run_encode(plan: EncodePlan, value: Value, descriptors: ValueDescriptors) -> JsonValue:
    """Encode *value* as ``json`` per *plan*, propagating the serializer's sentinels."""
    return JsonValue(encode_value(plan, value, descriptors.exception_field_encodes))


def run_decode(
    node: IrDecode,
    value: Value,
    target: TypeDescriptor,
    *,
    default_resolver: DefaultResolver,
) -> Value:
    """Convert *value* per *node* into the type *target* describes; raise
    ``AglCastConversion`` on failure.

    A ``RAISE_VALUE_PARSE_ERROR`` node is a derived ``parse`` of text a program holds
    (:func:`read_derived`); any other decodes the source's wire form.
    """
    if node.failure_mode is ConversionFailureMode.RAISE_VALUE_PARSE_ERROR:
        return read_derived(
            cast(TextValue, value).value, target, host=False, default_resolver=default_resolver
        )
    return decode_wire(node.source, value, target, default_resolver=default_resolver)


def decode_wire(
    source: DecodeSource,
    value: Value,
    target: TypeDescriptor,
    *,
    default_resolver: DefaultResolver,
) -> Value:
    """Validate and decode a *source* kind *value* with *target*'s recipe; raise
    ``AglCastConversion`` on failure.
    """
    recipe = cast(DecodeRecipe, target.decode)
    if source is DecodeSource.JSON:
        obj: object = cast(JsonValue, value).raw
    else:
        obj = _text_wire(cast(TextValue, value).value, target, host=False)
    return _decode_from_json(recipe, obj, default_resolver)


def _text_wire(
    text: str, target: TypeDescriptor, *, host: bool, cursor: PlanCursor | None = None
) -> object:
    """Read *text*, as a program or a *host* writes it, as the wire form of *target*."""
    recipe = cast(DecodeRecipe, target.decode)
    defs = dict(recipe.defs)
    try:
        if host:
            return host_param_text_to_json(text, recipe.decode, defs, cursor=cursor)
        return host_text_to_json(
            text, recipe.decode, defs, agent_command_fallback=False, cursor=cursor
        )
    except ValueError as exc:
        raise AglCastConversion(str(exc)) from exc


def read_derived(
    text: str,
    target: TypeDescriptor,
    *,
    host: bool,
    default_resolver: DefaultResolver,
    cursor: PlanCursor | None = None,
) -> Value:
    """Read *text* as the derived ``parse`` of *target* does; raise ``AglCastConversion``.

    *host* selects the reading of text a host supplies over that of text a program holds.
    *cursor* follows the type's parse plan.
    ``unit``, which has no wire form, is read from ``()``.
    """
    term = target.term
    if isinstance(term, UnitTerm):
        if text.strip(" \t\n\r") == "()":
            return UNIT_VALUE
        raise AglCastConversion("expected '()'")
    if isinstance(term, ScalarTerm) and term.kind is TermScalarKind.TEXT:
        return TextValue(text)
    return _decode_from_json(
        cast(DecodeRecipe, target.decode),
        _text_wire(text, target, host=host, cursor=cursor),
        default_resolver,
        planned=cursor is not None,
    )


def _decode_from_json(
    recipe: DecodeRecipe, obj: object, default_resolver: DefaultResolver, *, planned: bool = False
) -> Value:
    """JSON-Schema validate → decode.

    Only an *obj* read by a parse plan (*planned*) can hold typed slot results. Any other is
    validated as it is: a ``json`` value may share subtrees, which a copy would expand.
    """
    defs = dict(recipe.defs)
    wire = wire_value(obj) if planned else obj
    errors = classify_violations(
        validator_for_schema(recipe.json_schema).iter_errors(wire), recipe.decode, defs
    )
    if errors:
        raise AglCastConversion(violations_summary(errors))

    try:
        return decode_value(recipe.decode, obj, defs, default_resolver=default_resolver)
    except ValueError as exc:
        raise AglCastConversion(str(exc)) from exc
