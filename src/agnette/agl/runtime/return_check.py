"""Checks an extern's decoded return value against its declared type.

The declared type is a ``TypeTerm`` whose type-variable leaves the call has resolved to the
terms of the descriptors it carries; a leaf nothing resolves is ``UnknownTerm`` and accepts
any value. The walk reads each node of the value once, by its runtime class and the
program's nominal shapes, and never re-serializes. It is iterative, so value depth costs no
Python recursion, and identity-memoized, so shared and cyclic values terminate.

Eval-free: it reads only IR data and runtime values.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import assert_never

from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.program import NominalDescriptor, nominal_conforms
from agnette.agl.ir.type_terms import (
    ArrayTerm,
    DictTerm,
    EnumShape,
    ExceptionShape,
    NominalShape,
    NominalTerm,
    OpaqueTerm,
    ParamTerm,
    RecordShape,
    ScalarKind,
    ScalarTerm,
    TraitTerm,
    TypeTerm,
    UnitTerm,
    UnknownTerm,
    render_term,
    substitute_params,
)
from agnette.agl.semantics.values import (
    ArrayValue,
    BoolValue,
    ConstructorValue,
    DecimalValue,
    DictValue,
    ExceptionValue,
    IntValue,
    IrClosureValue,
    JsonValue,
    RecordValue,
    TextValue,
    TraitValue,
    UnitValue,
    Value,
)

__all__ = ["ExpectedReturn", "ReturnMismatch", "check_return"]

_SCALAR_VALUES: Mapping[ScalarKind, type] = {
    ScalarKind.TEXT: TextValue,
    ScalarKind.INT: IntValue,
    ScalarKind.DECIMAL: DecimalValue,
    ScalarKind.BOOL: BoolValue,
    ScalarKind.JSON: JsonValue,
}


class ReturnMismatch(Exception):
    """A return value does not have its declared type."""


@dataclass(frozen=True, slots=True)
class ExpectedReturn:
    """The declared return type of one call, with the program tables that give it meaning."""

    term: TypeTerm
    shapes: Mapping[NominalId, NominalShape]
    nominals: Mapping[NominalId, NominalDescriptor]


def check_return(value: Value, expected: ExpectedReturn) -> None:
    """Raise :class:`ReturnMismatch` unless *value* has the type *expected* declares.

    Records and enum members are matched by nominal identity and their fields checked at the
    declared arguments; an exception also matches through its ``extends`` chain.
    """
    _Walk(expected).run(value)


class _Walk:
    """One check: the pending ``(value, term)`` pairs, the pairs done, and resolved nominals."""

    def __init__(self, expected: ExpectedReturn) -> None:
        self._expected = expected
        self._pending: list[tuple[Value, TypeTerm]] = []
        # Keyed by identity: every term of a pair is the root's part or interned in `_terms`.
        self._done: set[tuple[int, int]] = set()
        self._terms: dict[TypeTerm, TypeTerm] = {}
        self._resolved: dict[TypeTerm, tuple[tuple[str, TypeTerm], ...]] = {}

    def run(self, value: Value) -> None:
        self._pending.append((value, self._expected.term))
        while self._pending:
            value, term = self._pending.pop()
            key = (id(value), id(term))
            if key in self._done:
                continue
            self._done.add(key)
            if not self._step(value, term):
                raise ReturnMismatch(
                    f"expected {render_term(term, self._expected.shapes)},"
                    f" found {type(value).__name__.removesuffix('Value').lower()}"
                )

    def _step(self, value: Value, term: TypeTerm) -> bool:
        """Check *value* against *term* itself and queue the checks of its parts."""
        match term:
            case UnknownTerm():
                return True
            case UnitTerm():
                return isinstance(value, UnitValue)
            case ScalarTerm(kind=kind):
                return isinstance(value, _SCALAR_VALUES[kind])
            case OpaqueTerm():
                return isinstance(value, (IrClosureValue, ConstructorValue))
            case TraitTerm(nominal=nominal):
                return isinstance(value, TraitValue) and value.nominal == nominal
            case ArrayTerm(elem=elem):
                if not isinstance(value, ArrayValue):
                    return False
                self._pending.extend((element, elem) for element in value.elements)
                return True
            case DictTerm(key=key_term, value=value_term):
                if not isinstance(value, DictValue):
                    return False
                for key, item in value.items():
                    self._pending.append((key, key_term))
                    self._pending.append((item, value_term))
                return True
            case NominalTerm():
                return self._nominal(value, term)
            case ParamTerm():  # pragma: no cover
                raise AssertionError("a return type's leaves are resolved before the check")
            case _ as unreachable:  # pragma: no cover
                assert_never(unreachable)

    def _nominal(self, value: Value, term: NominalTerm) -> bool:
        shape = self._expected.shapes[term.nominal]
        match shape:
            case ExceptionShape():
                return isinstance(value, ExceptionValue) and nominal_conforms(
                    self._expected.nominals, value.nominal, (term.nominal,)
                )
            case RecordShape(fields=fields):
                if not isinstance(value, RecordValue) or value.nominal != term.nominal:
                    return False
                resolved = self._resolved.get(term)
                if resolved is None:
                    resolved = self._resolved[term] = tuple(
                        (field.name, self._intern(substitute_params(field.type, term.args)))
                        for field in fields
                    )
                self._pending.extend((value.fields[name], typ) for name, typ in resolved)
                return True
            case EnumShape(members=members):
                if not isinstance(value, RecordValue):
                    return False
                for member in members:
                    if member.nominal == value.nominal:
                        args = tuple(substitute_params(arg, term.args) for arg in member.args)
                        member_term = self._intern(NominalTerm(member.nominal, args))
                        self._pending.append((value, member_term))
                        return True
                return False
            case _ as unreachable:  # pragma: no cover
                assert_never(unreachable)

    def _intern(self, term: TypeTerm) -> TypeTerm:
        """Return the one retained term equal to *term*, so an identity names it for the walk."""
        return self._terms.setdefault(term, term)
