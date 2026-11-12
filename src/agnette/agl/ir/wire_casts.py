"""The cast matrix of the wire-kind sources: what ``text``, ``json`` and ``unit`` values become.

``wire_cast`` is the one place that chooses the conversion of a ``text``, ``json`` or ``unit``
source into a target, from the source kind and the target's class. The checker classifies every
cast from such a source through it (``semantics.type_table.cast_classification``), and the
evaluator applies it to every ``IrDecode``, on the type its target descriptor denotes, so a cast
to a type parameter behaves exactly like the same cast at the concrete instantiation.

Imports nothing beyond the IR leaves.
"""

from __future__ import annotations

import enum

from agnette.agl.ir.contracts import DecodeSource
from agnette.agl.ir.type_terms import ScalarKind, ScalarTerm, TypeTerm, UnitTerm

__all__ = ["WireCast", "WireTarget", "wire_cast", "wire_target_of_term"]


class WireTarget(enum.Enum):
    """The class of a cast target that decides its conversion from a wire-kind source."""

    TEXT = "text"
    JSON = "json"
    UNIT = "unit"
    DECODABLE = "decodable"  # any other type with a wire form
    NONE = "none"  # a type no value converts to


class WireCast(enum.Enum):
    """How a wire-kind source converts into a target."""

    IDENTITY = "identity"
    EMBED_TEXT = "embed_text"  # ``text`` as ``json``: the JSON string
    RENDER_JSON = "render_json"  # ``json`` as ``text``: its rendering
    DECODE = "decode"  # the target's decoding of the source's wire form
    REJECT = "reject"


def wire_cast(source: DecodeSource, target: WireTarget, *, parse: bool = False) -> WireCast:
    """Choose the conversion of a *source* kind value into a *target* class.

    *parse* selects ``std/value::parse``, which decodes ``text`` into ``json`` instead of
    embedding it. A ``unit`` source converts only to ``unit``.
    """
    match source, target:
        case _, WireTarget.NONE:
            return WireCast.REJECT
        case DecodeSource.UNIT, WireTarget.UNIT:
            return WireCast.IDENTITY
        case DecodeSource.UNIT, _:
            return WireCast.REJECT
        case _, WireTarget.UNIT:
            return WireCast.REJECT
        case DecodeSource.TEXT, WireTarget.TEXT:
            return WireCast.IDENTITY
        case DecodeSource.JSON, WireTarget.JSON:
            return WireCast.IDENTITY
        case DecodeSource.TEXT, WireTarget.JSON:
            return WireCast.DECODE if parse else WireCast.EMBED_TEXT
        case DecodeSource.JSON, WireTarget.TEXT:
            return WireCast.RENDER_JSON
        case _:
            return WireCast.DECODE


def wire_target_of_term(term: TypeTerm) -> WireTarget:
    """Return the class of the target type *term* denotes.

    A term with no wire form never reaches a descriptor, so none is a ``NONE`` target. The
    ``TypeTerm`` counterpart of ``semantics.type_table._wire_target_of``.
    """
    match term:
        case ScalarTerm(kind=ScalarKind.TEXT):
            return WireTarget.TEXT
        case ScalarTerm(kind=ScalarKind.JSON):
            return WireTarget.JSON
        case UnitTerm():
            return WireTarget.UNIT
        case _:
            return WireTarget.DECODABLE
