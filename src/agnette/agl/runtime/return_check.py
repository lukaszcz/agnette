"""Checks an extern's decoded return value against its declared type, only under self-validation.

The declared type is a ``TypeTerm`` whose type-variable leaves the call has resolved to the
terms of the descriptors it carries; a leaf nothing resolves is ``UnknownTerm`` and accepts
any value. The walk checks runtime classes and nominal shapes without re-serializing.
It is iterative and memoized by container and canonical type, so sharing and cycles
terminate even when phantom type arguments grow. Scalar and unit elements are checked
in place and an unknown term not at all. A mismatch is named by the display term of its
position, which is derived from the declared one along the path only then.

Eval-free: it reads only IR data and runtime values.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import NoReturn, assert_never, cast

from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.program import NominalDescriptor, nominal_conforms
from agnette.agl.ir.type_terms import (
    AliasTerm,
    ArrayTerm,
    DictTerm,
    EnumMember,
    EnumShape,
    ExceptionShape,
    FunctionTerm,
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
    canonicalize_data_term,
    member_display,
    member_term,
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
    display: TypeTerm
    """How a mismatch names ``term``."""
    shapes: Mapping[NominalId, NominalShape]
    nominals: Mapping[NominalId, NominalDescriptor]


def check_return(value: Value, expected: ExpectedReturn) -> None:
    """Raise :class:`ReturnMismatch` unless *value* has the type *expected* declares.

    Records and enum members are matched by nominal identity and their fields checked at the
    declared arguments; an exception also matches through its ``extends`` chain, and its
    fields are checked as a record's are.
    """
    term = expected.term
    if isinstance(term, UnknownTerm):
        return
    leaf = _leaf_class(term)
    if leaf is None:
        _Walk(expected).run(value)
    elif type(value) is not leaf:
        raise _mismatch(value, expected, None)


def _leaf_class(term: TypeTerm) -> type | None:
    """Return the one value class a scalar or unit *term* admits, else ``None``."""
    match term:
        case ScalarTerm(kind=kind):
            return _SCALAR_VALUES[kind]
        case UnitTerm():
            return UnitValue
        case _:
            return None


_Step = Callable[[TypeTerm], TypeTerm]
"""Derives a part's display term from its whole's."""

_Path = tuple["_Path", str | None, object, _Step] | None
"""Where a value sits: its parent's path, what it is of that parent, its key or index, and the
step deriving its display term. A step to the same value under another type has no ``what``."""


def _structure(display: TypeTerm) -> TypeTerm:
    """Return *display* without the aliases naming it."""
    while isinstance(display, AliasTerm):
        display = substitute_params(display.target, display.args)
    return display


def _element(display: TypeTerm) -> TypeTerm:
    return cast(ArrayTerm, _structure(display)).elem


def _key(display: TypeTerm) -> TypeTerm:
    return cast(DictTerm, _structure(display)).key


def _value(display: TypeTerm) -> TypeTerm:
    return cast(DictTerm, _structure(display)).value


def _field(declared: TypeTerm, display: TypeTerm) -> TypeTerm:
    """Return the display term of a field *declared* so in the nominal *display*."""
    return substitute_params(declared, cast(NominalTerm, _structure(display)).args)


def _member(member: EnumMember, display: TypeTerm) -> TypeTerm:
    """Return the display term of *member* of the enum *display*."""
    return member_display(member, cast(NominalTerm, _structure(display)).args)


def _mismatch(value: Value, expected: ExpectedReturn, path: _Path) -> ReturnMismatch:
    steps: list[_Step] = []
    where: list[str] = []
    while path is not None:
        path, what, label, step = path
        steps.append(step)
        if what is not None:
            where.append(f"{what} {label!r} of ")
    display = expected.display
    for step in reversed(steps):
        display = step(display)
    found = type(value).__name__.removesuffix("Value").lower()
    return ReturnMismatch(
        f"expected {render_term(display, expected.shapes)}, got {found}"
        + (f" at {''.join(where)}the result" if where else "")
    )


class _Walk:
    """One check: the container nodes still to read and those already queued."""

    def __init__(self, expected: ExpectedReturn) -> None:
        self._expected = expected
        self._pending: list[tuple[Value, TypeTerm, _Path]] = []
        # Values live in the result graph; canonical terms are retained in `_terms`.
        self._done: set[tuple[int, int]] = set()
        self._terms: dict[TypeTerm, TypeTerm] = {}
        self._resolved: dict[int, tuple[tuple[str, TypeTerm, type | None, _Step], ...]] = {}
        self._members: dict[int, dict[NominalId, tuple[TypeTerm, _Step]]] = {}

    def run(self, value: Value) -> None:
        self._expect(value, self._intern(self._expected.term), None)
        while self._pending:
            self._visit(*self._pending.pop())

    def _fail(self, value: Value, path: _Path) -> NoReturn:
        raise _mismatch(value, self._expected, path)

    def _expect(self, value: Value, term: TypeTerm, path: _Path) -> None:
        """Check *value* against *term*, queueing it when it is a container."""
        match term:
            case ArrayTerm() | DictTerm() | NominalTerm():
                key = (id(value), id(term))
                if key not in self._done:
                    self._done.add(key)
                    self._pending.append((value, term, path))
            case UnknownTerm():
                return
            case ScalarTerm() | UnitTerm():
                if type(value) is not _leaf_class(term):
                    self._fail(value, path)
            case FunctionTerm() | OpaqueTerm():
                if not isinstance(value, (IrClosureValue, ConstructorValue)):
                    self._fail(value, path)
            case TraitTerm(nominal=nominal):
                if not (isinstance(value, TraitValue) and value.nominal == nominal):
                    self._fail(value, path)
            case ParamTerm() | AliasTerm():  # pragma: no cover
                raise AssertionError("a return type has no open leaf and names no alias")
            case _ as unreachable:  # pragma: no cover
                assert_never(unreachable)

    def _each(
        self,
        children: Iterable[tuple[object, Value]],
        term: TypeTerm,
        path: _Path,
        what: str,
        step: _Step,
    ) -> None:
        """Check each ``(label, child)`` against *term*; scalars and unit run without queueing."""
        leaf = _leaf_class(term)
        for label, child in children:
            if leaf is None:
                self._expect(child, term, (path, what, label, step))
            elif type(child) is not leaf:
                self._fail(child, (path, what, label, step))

    def _visit(self, value: Value, term: TypeTerm, path: _Path) -> None:
        """Check the container *value* against its container *term* and read its parts."""
        match term:
            case ArrayTerm(elem=elem):
                if not isinstance(value, ArrayValue):
                    self._fail(value, path)
                if not isinstance(elem, UnknownTerm):
                    self._each(enumerate(value.elements), elem, path, "element", _element)
            case DictTerm(key=key_term, value=value_term):
                if not isinstance(value, DictValue):
                    self._fail(value, path)
                self._dict(value, key_term, value_term, path)
            case NominalTerm():
                self._nominal(value, term, path)
            case _:  # pragma: no cover
                raise AssertionError("only container terms are queued")

    def _dict(
        self, value: DictValue, key_term: TypeTerm, value_term: TypeTerm, path: _Path
    ) -> None:
        """Check *value* against its key and value terms."""
        text_keys = isinstance(key_term, UnknownTerm) or (
            isinstance(key_term, ScalarTerm) and key_term.kind is ScalarKind.TEXT
        )
        unknown_values = isinstance(value_term, UnknownTerm)
        if value.is_text_keyed() and text_keys:
            if not unknown_values:
                self._each(value.text_items(), value_term, path, "value for key", _value)
        elif not (unknown_values and isinstance(key_term, UnknownTerm)):
            for key, item in value.items():
                self._expect(key, key_term, (path, "key", key, _key))
                self._expect(item, value_term, (path, "value for key", key, _value))

    def _nominal(self, value: Value, term: NominalTerm, path: _Path) -> None:
        shape = self._expected.shapes[term.nominal]
        match shape:
            case ExceptionShape():
                if not (
                    isinstance(value, ExceptionValue)
                    and nominal_conforms(self._expected.nominals, value.nominal, (term.nominal,))
                ):
                    self._fail(value, path)
                self._fields(value.fields, term, shape, path)
            case RecordShape():
                if not isinstance(value, RecordValue) or value.nominal != term.nominal:
                    self._fail(value, path)
                self._fields(value.fields, term, shape, path)
            case EnumShape(members=members):
                if not isinstance(value, RecordValue):
                    self._fail(value, path)
                by_nominal = self._members.get(id(term))
                if by_nominal is None:
                    by_nominal = self._members[id(term)] = {
                        member.nominal: (
                            self._intern(member_term(member, term.args)),
                            partial(_member, member),
                        )
                        for member in members
                    }
                selected = by_nominal.get(value.nominal)
                if selected is None:
                    self._fail(value, path)
                member_type, step = selected
                self._expect(value, member_type, (path, None, None, step))
            case _ as unreachable:  # pragma: no cover
                assert_never(unreachable)

    def _fields(
        self,
        values: Mapping[str, Value],
        term: NominalTerm,
        shape: RecordShape | ExceptionShape,
        path: _Path,
    ) -> None:
        """Check each declared field of a record or exception at *term*'s arguments."""
        resolved = self._resolved.get(id(term))
        if resolved is None:
            declared = (
                [(field.name, field.type, field.display) for field in shape.fields]
                if isinstance(shape, RecordShape)
                else shape.fields
            )
            resolved = self._resolved[id(term)] = tuple(
                (name, field_term, _leaf_class(field_term), partial(_field, display))
                for name, typ, display in declared
                for field_term in (self._intern(substitute_params(typ, term.args)),)
            )
        for name, field_term, leaf, step in resolved:
            field = values[name]
            if leaf is None:
                self._expect(field, field_term, (path, "field", name, step))
            elif type(field) is not leaf:
                self._fail(field, (path, "field", name, step))

    def _intern(self, term: TypeTerm) -> TypeTerm:
        """Intern by the parts of *term* that the walk can check."""
        cached = self._terms.get(term)
        if cached is not None:
            return cached
        if isinstance(term, TraitTerm):
            canonical: TypeTerm = TraitTerm(
                term.nominal, term.name, (UnknownTerm(),) * len(term.args)
            )
        elif isinstance(term, FunctionTerm):
            canonical = OpaqueTerm("function")
        else:
            canonical = canonicalize_data_term(
                term, self._expected.shapes, self._intern, phantom=UnknownTerm()
            )
        result = self._terms.setdefault(canonical, canonical)
        self._terms[term] = result
        return result
