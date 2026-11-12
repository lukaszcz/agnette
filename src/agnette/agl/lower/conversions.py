"""Conversion planner for the AgL lowering phase.

``plan_conversion(source, target, kind)`` is the ONLY place that reads checker
``Type`` objects to choose a cast's conversion.  Once this returns, the conversion
is fully pre-resolved: a total conversion carries its strategy or encode plan, and a
decoding one reads the target's decode recipe from its type descriptor
(``lower.descriptors``), so the evaluator never sniffs checker types.

Strategy selection follows the cast matrix and the ``CastKind`` classification
(``semantics.type_table.cast_classification``):
total casts (``TOTAL_NOOP`` / ``TOTAL_RENDER`` / ``TOTAL_JSON``) never fail;
finite JSON sources carry a static encode plan, while a statically
JSON-convertible growing polymorphic-recursive source gets an explicit
generic-template strategy because it has no finite concrete plan. Fallible casts
(``decimal → int`` narrowing, ``text → T``, ``json → T``) decode through the
target's descriptor.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, TypeAlias, assert_never

from agnette.agl.ir.contracts import ConversionStrategy, DecodeSource, JsonEncoding
from agnette.agl.semantics.type_table import TypeTable
from agnette.agl.semantics.types import (
    BottomType,
    CastKind,
    DecimalType,
    IntType,
    TextType,
    Type,
)
from agnette.agl.type_schema import build_encode_plan

__all__ = [
    "ConversionCastKind",
    "ConversionPlan",
    "DecodingConversion",
    "TotalConversion",
    "plan_conversion",
]

#: The cast kinds a plan implements: a nominal downcast lowers to its own
#: IR node, and the checker rejects a static-error cast.
ConversionCastKind: TypeAlias = Literal[
    CastKind.TOTAL_NOOP,
    CastKind.TOTAL_RENDER,
    CastKind.TOTAL_JSON,
    CastKind.IDENTITY_UPCAST,
    CastKind.FALLIBLE,
]


@dataclass(frozen=True, slots=True)
class TotalConversion:
    """A cast needing no target descriptor: lowers to an ``IrConvert``."""

    conversion: ConversionStrategy | JsonEncoding
    source_label: str
    target_label: str


@dataclass(frozen=True, slots=True)
class DecodingConversion:
    """A cast that decodes into *target* from a *source* kind value: lowers to an ``IrDecode``."""

    source: DecodeSource
    source_label: str
    target: Type


ConversionPlan: TypeAlias = TotalConversion | DecodingConversion


def plan_conversion(
    source: Type, target: Type, kind: ConversionCastKind, type_table: TypeTable
) -> ConversionPlan:
    """Plan a cast ``(source, target, kind)``.

    *type_table* resolves the source's field/variant shapes for ``as json``.
    """
    source_label = repr(source)
    target_label = repr(target)

    def total(conversion: ConversionStrategy | JsonEncoding) -> TotalConversion:
        return TotalConversion(conversion, source_label, target_label)

    # Bottom never supplies a runtime value. Its cast may have been classified
    # against an expected target type, so make the unreachable conversion
    # explicit before any target-specific planning.
    if isinstance(source, BottomType):
        return total(ConversionStrategy.NOOP)

    match kind:
        case CastKind.TOTAL_NOOP:
            # int → decimal is the only widening no-op; everything else returns
            # the value unchanged (identity / already-assignable).
            if isinstance(source, IntType) and isinstance(target, DecimalType):
                return total(ConversionStrategy.WIDEN_INT_TO_DECIMAL)
            return total(ConversionStrategy.NOOP)
        case CastKind.TOTAL_RENDER:
            return total(ConversionStrategy.RENDER_TO_TEXT)
        case CastKind.TOTAL_JSON:
            # A growing polymorphic-recursive source is still known to have a
            # JSON representation even though no finite set of concrete
            # instantiations covers it; build_encode_plan picks the plan shape.
            encode_plan = build_encode_plan(source, type_table)
            return total(JsonEncoding(encode_plan.root, encode_plan.definitions))
        case CastKind.FALLIBLE:
            if isinstance(source, DecimalType) and isinstance(target, IntType):
                return total(ConversionStrategy.NARROW_DECIMAL_TO_INT)
            # cast_classification only yields FALLIBLE for decimal→int or a
            # text/json source; the remaining case is a json source.
            decode_source = DecodeSource.TEXT if isinstance(source, TextType) else DecodeSource.JSON
            return DecodingConversion(decode_source, source_label, target)
        case CastKind.IDENTITY_UPCAST:
            return total(ConversionStrategy.NOOP)
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)
