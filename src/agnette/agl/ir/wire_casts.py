"""The cast matrix of the wire-kind sources: what ``text`` and ``json`` values become.

``wire_cast`` chooses the conversion of a ``text`` or ``json`` source into a target, from the
source kind and the target's class. The evaluator applies it to every ``IrDecode``, on the
type its target descriptor denotes.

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
    UNIT = "unit"
    DECODABLE = "decodable"  # any other type with a wire form


class WireCast(enum.Enum):
    """How a wire-kind source converts into a target."""

    IDENTITY = "identity"
    DECODE = "decode"  # the target's decoding of the source's wire form
    REJECT = "reject"


def wire_cast(source: DecodeSource, target: WireTarget) -> WireCast:
    """Choose the conversion of a *source* kind value into a *target* class."""
    match source, target:
        case _, WireTarget.UNIT:
            return WireCast.REJECT
        case DecodeSource.TEXT, WireTarget.TEXT:
            return WireCast.IDENTITY
        case _:
            return WireCast.DECODE


def wire_target_of_term(term: TypeTerm) -> WireTarget:
    """Return the class of the target type *term* denotes.

    A term with no wire form never reaches a descriptor.
    """
    match term:
        case ScalarTerm(kind=ScalarKind.TEXT):
            return WireTarget.TEXT
        case UnitTerm():
            return WireTarget.UNIT
        case _:
            return WireTarget.DECODABLE
