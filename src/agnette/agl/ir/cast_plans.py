"""The one classification of casts between types, over their terms.

:func:`cast_plan` chooses the conversion a cast from one type into another performs,
from the two terms and the shapes of the nominals they name.

Imports nothing beyond the IR leaves.
"""

from __future__ import annotations

import enum
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.type_terms import (
    ArrayTerm,
    DictTerm,
    EnumShape,
    ExceptionShape,
    FunctionTerm,
    NominalShape,
    NominalTerm,
    OpaqueTerm,
    RecordShape,
    ScalarKind,
    ScalarTerm,
    ShapeFacts,
    TraitTerm,
    TypeTerm,
    UnitTerm,
    member_term,
    param_indices,
)

__all__ = ["CastAction", "CastPlan", "cast_plan", "is_decodable"]

_TEXT = ScalarTerm(ScalarKind.TEXT)
_INT = ScalarTerm(ScalarKind.INT)
_DECIMAL = ScalarTerm(ScalarKind.DECIMAL)
_JSON = ScalarTerm(ScalarKind.JSON)


class CastAction(enum.Enum):
    """How a cast converts its value."""

    KEEP = "keep"  # the value unchanged
    WIDEN = "widen"  # ``int`` to ``decimal``
    NARROW = "narrow"  # ``decimal`` to ``int``, which may fail
    SHOW = "show"  # the value's rendering
    PARSE = "parse"  # reading ``text``
    ENCODE = "encode"  # the value's ``json`` form
    DECODE = "decode"  # reading ``json``
    CHECK = "check"  # the value unchanged if it is one of ``CastPlan.nominals``
    NONE = "none"  # no conversion


@dataclass(frozen=True, slots=True)
class CastPlan:
    """A cast's action and, for ``CHECK``, the nominals a value may have."""

    action: CastAction
    nominals: tuple[NominalId, ...] = ()


def cast_plan(
    source: TypeTerm, target: TypeTerm, shapes: Mapping[NominalId, NominalShape]
) -> CastPlan:
    """Plan the cast from *source* into *target*.

    *shapes* must cover the registered nominals of both terms and, transitively, their
    members and exception bases; it may build them on lookup.
    """
    if source == target:
        return CastPlan(CastAction.KEEP)
    if source == _INT and target == _DECIMAL:
        return CastPlan(CastAction.WIDEN)
    if source == _DECIMAL and target == _INT:
        return CastPlan(CastAction.NARROW)
    if target == _TEXT:
        return CastPlan(CastAction.SHOW)
    if target == _JSON:
        # A type mentioning a parameter has no JSON form: casts are compiled once.
        convertible = next(param_indices(source), None) is None and _has(
            source, shapes, lambda facts: facts.json_ok
        )
        return CastPlan(CastAction.ENCODE if convertible else CastAction.NONE)
    if isinstance(target, (UnitTerm, FunctionTerm, TraitTerm, OpaqueTerm)):
        return CastPlan(CastAction.NONE)
    if source == _TEXT:
        return CastPlan(CastAction.PARSE)
    if source == _JSON:
        exception = isinstance(target, NominalTerm) and isinstance(
            shapes.get(target.nominal), ExceptionShape
        )
        return CastPlan(CastAction.NONE if exception else CastAction.DECODE)
    if isinstance(source, NominalTerm) and isinstance(target, NominalTerm):
        return _nominal_plan(source, target, shapes)
    return CastPlan(CastAction.NONE)


def _nominal_plan(
    source: NominalTerm, target: NominalTerm, shapes: Mapping[NominalId, NominalShape]
) -> CastPlan:
    source_shape, target_shape = shapes[source.nominal], shapes[target.nominal]
    if isinstance(source_shape, ExceptionShape) or isinstance(target_shape, ExceptionShape):
        if not (
            isinstance(source_shape, ExceptionShape) and isinstance(target_shape, ExceptionShape)
        ):
            return CastPlan(CastAction.NONE)
        if _extends(source.nominal, target.nominal, shapes):
            return CastPlan(CastAction.KEEP)
        if _extends(target.nominal, source.nominal, shapes):
            return CastPlan(CastAction.CHECK, (target.nominal,))
        return CastPlan(CastAction.NONE)
    source_members = _members(source, source_shape)
    target_members = frozenset(_members(target, target_shape))
    shared = tuple(member for member in source_members if member in target_members)
    if not shared:
        return CastPlan(CastAction.NONE)
    # An enum value narrows into a record even when it has no other member.
    narrows = isinstance(source_shape, EnumShape) and isinstance(target_shape, RecordShape)
    if len(shared) == len(source_members) and not narrows:
        return CastPlan(CastAction.KEEP)
    return CastPlan(CastAction.CHECK, tuple(member.nominal for member in shared))


def _members(term: NominalTerm, shape: RecordShape | EnumShape) -> tuple[NominalTerm, ...]:
    """Return the records a value of *term* may be."""
    if isinstance(shape, RecordShape):
        return (term,)
    return tuple(member_term(member, term.args) for member in shape.members)


def _extends(
    nominal: NominalId, ancestor: NominalId, shapes: Mapping[NominalId, NominalShape]
) -> bool:
    """Whether exception *nominal* descends from *ancestor*."""
    shape = shapes[nominal]
    while isinstance(shape, ExceptionShape) and shape.base is not None:
        if shape.base == ancestor:
            return True
        shape = shapes[shape.base]
    return False


def is_decodable(term: TypeTerm, shapes: Mapping[NominalId, NominalShape]) -> bool:
    """Whether the closed type *term* can be read from its wire form.

    :func:`cast_plan` does not consult it: the checker requires decodability itself.
    """
    return _has(term, shapes, lambda facts: facts.decodable)


def _has(
    term: TypeTerm,
    shapes: Mapping[NominalId, NominalShape],
    flag: Callable[[ShapeFacts], bool],
) -> bool:
    """Whether *term* has the data property whose declaration flag *flag* reads."""
    match term:
        case ScalarTerm():
            return True
        case ArrayTerm(elem=elem):
            return _has(elem, shapes, flag)
        case DictTerm(key=key, value=value):
            return (
                _is_hashable(key, shapes) and _has(key, shapes, flag) and _has(value, shapes, flag)
            )
        case NominalTerm():
            return _nominal_has(term, shapes, flag, lambda arg: _has(arg, shapes, flag))
        case _:
            return False


def _is_hashable(term: TypeTerm, shapes: Mapping[NominalId, NominalShape]) -> bool:
    if isinstance(term, ScalarTerm):
        return True
    return isinstance(term, NominalTerm) and _nominal_has(
        term, shapes, lambda facts: facts.hashable, lambda arg: _is_hashable(arg, shapes)
    )


def _nominal_has(
    term: NominalTerm,
    shapes: Mapping[NominalId, NominalShape],
    flag: Callable[[ShapeFacts], bool],
    arg_has: Callable[[TypeTerm], bool],
) -> bool:
    shape = shapes.get(term.nominal)
    # An identity no declaration carries has nothing flagged against it.
    if shape is None:
        return True
    return (
        flag(shape.facts)
        and all(arg_has(term.args[i]) for i in shape.relevant)
        and all(_is_hashable(term.args[i], shapes) for i in shape.facts.key_params)
    )
