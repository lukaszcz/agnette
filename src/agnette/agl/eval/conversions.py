"""Frontend-free cast/conversion executor for the AgL IR evaluator.

``run_convert`` executes an ``IrConvert``'s typeless total conversion and
``run_decode`` an ``IrDecode``'s decode against a runtime ``Value``, reading the
decode recipe from the target type descriptor; each returns the converted ``Value``.
On an expected decode failure ``run_decode`` raises the module-private ``AglCastConversion``
sentinel (carrying the message + user-facing source/target labels + rendered raw value); the
caller wraps it into the appropriate ``CastError`` / ``ValueParseError`` /
``BoolValue(False)``.  ``WIDEN_INT_TO_DECIMAL`` instead raises
``AglArithmeticSignal`` when the int is too large for the pinned decimal
context (see ``semantics.arithmetic.int_to_decimal``); the caller converts it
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
from agnette.agl.ir.wire_casts import WireCast, wire_cast, wire_target_of_term
from agnette.agl.runtime.codec import classify_violations, violations_summary
from agnette.agl.runtime.convert import DefaultResolver, decode_value, validator_for_schema
from agnette.agl.runtime.render import render_value
from agnette.agl.runtime.serialize import encode_value
from agnette.agl.runtime.value_decode import host_text_to_json
from agnette.agl.semantics.arithmetic import int_to_decimal
from agnette.agl.semantics.values import (
    DecimalValue,
    IntValue,
    JsonValue,
    TextValue,
    Value,
)

__all__ = ["AglCastConversion", "run_convert", "run_decode", "run_encode"]

#: Decode recipe of ``int``, which a ``decimal`` narrowing validates against.
_INT_RECIPE = DecodeRecipe(
    json_schema='{"type": "integer"}', decode=ScalarDecode(ScalarKind.INT), defs=()
)


class AglCastConversion(Exception):
    """Sentinel: a fallible cast conversion failed for an expected reason.

    Carries the reason (a clause the evaluator appends to the cast it names),
    source/target labels, and raw value text used to build a ``CastError`` or
    ``ValueParseError``.
    """

    def __init__(self, message: str, *, source_label: str, target_label: str, raw: str) -> None:
        super().__init__(message)
        self.message = message
        self.source_label = source_label
        self.target_label = target_label
        self.raw = raw


def run_convert(
    node: IrConvert,
    value: Value,
    descriptors: ValueDescriptors,
    *,
    default_resolver: DefaultResolver,
) -> Value:
    """Execute *node*'s total conversion against *value*.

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
            return DecimalValue(int_to_decimal(cast(IntValue, value).value))
        case ConversionStrategy.NARROW_DECIMAL_TO_INT:
            return _decode_from_json(
                _INT_RECIPE,
                cast(DecimalValue, value).value,
                value,
                node.source_label,
                node.target_label,
                descriptors,
                default_resolver,
            )
        case ConversionStrategy.RENDER_TO_TEXT:
            return TextValue(render_value(value, descriptors))
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


def run_encode(plan: EncodePlan, value: Value, descriptors: ValueDescriptors) -> JsonValue:
    """Encode *value* as ``json`` per *plan*, propagating the serializer's sentinels."""
    return JsonValue(encode_value(plan, value, descriptors.exception_field_encodes))


def run_decode(
    node: IrDecode,
    value: Value,
    target: TypeDescriptor,
    descriptors: ValueDescriptors,
    *,
    default_resolver: DefaultResolver,
) -> Value:
    """Convert *value* per *node* into the type *target* describes; raise
    ``AglCastConversion`` on failure.

    The conversion is the one ``wire_cast`` chooses for the source kind and the target's
    type, so a forwarded target behaves as the same cast at the concrete type. A
    ``RAISE_VALUE_PARSE_ERROR`` node is a ``parse``.
    """
    parse = node.failure_mode is ConversionFailureMode.RAISE_VALUE_PARSE_ERROR
    match wire_cast(node.source, wire_target_of_term(target.term), parse=parse):
        case WireCast.IDENTITY:
            return value
        case WireCast.EMBED_TEXT:
            return JsonValue(cast(TextValue, value).value)
        case WireCast.RENDER_JSON:
            return TextValue(render_value(value, descriptors))
        case WireCast.REJECT:
            raise AglCastConversion(
                f"a {node.source.value} value cannot be decoded into this type",
                source_label=node.source_label,
                target_label=target.label,
                raw=render_value(value, descriptors),
            )
        case WireCast.DECODE:
            return _decode_wire(node, value, target, descriptors, default_resolver)
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


def _decode_wire(
    node: IrDecode,
    value: Value,
    target: TypeDescriptor,
    descriptors: ValueDescriptors,
    default_resolver: DefaultResolver,
) -> Value:
    """Validate and decode a ``text`` or ``json`` *value* with *target*'s recipe."""
    recipe = cast(DecodeRecipe, target.decode)
    if node.source is DecodeSource.JSON:
        obj: object = cast(JsonValue, value).raw
    else:
        try:
            obj = host_text_to_json(
                cast(TextValue, value).value,
                recipe.decode,
                dict(recipe.defs),
                agent_command_fallback=False,
            )
        except ValueError as exc:
            raise AglCastConversion(
                str(exc),
                source_label=node.source_label,
                target_label=target.label,
                raw=render_value(value, descriptors),
            ) from exc
    return _decode_from_json(
        recipe,
        obj,
        value,
        node.source_label,
        target.label,
        descriptors,
        default_resolver,
    )


def _decode_from_json(
    recipe: DecodeRecipe,
    obj: object,
    value: Value,
    source_label: str,
    target_label: str,
    descriptors: ValueDescriptors,
    default_resolver: DefaultResolver,
) -> Value:
    """JSON-Schema validate → decode."""
    defs = dict(recipe.defs)
    errors = classify_violations(
        validator_for_schema(recipe.json_schema).iter_errors(obj), recipe.decode, defs
    )
    if errors:
        raise AglCastConversion(
            violations_summary(errors),
            source_label=source_label,
            target_label=target_label,
            raw=render_value(value, descriptors),
        )

    try:
        return decode_value(recipe.decode, obj, defs, default_resolver=default_resolver)
    except ValueError as exc:
        raise AglCastConversion(
            str(exc),
            source_label=source_label,
            target_label=target_label,
            raw=render_value(value, descriptors),
        ) from exc
