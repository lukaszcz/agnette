"""Runtime-neutral type terms and nominal shapes.

A *term* is a type as the wire-format derivation sees it: scalars, ``unit``, ``array``,
``dict``, a nominal applied to argument terms, and a positional ``ParamTerm`` leaf.  A
*shape* is everything the derivation reads about one nominal declaration, with its field
and member types as terms over the declaration's own parameters.  Together they let one
derivation (``agnette.agl.type_derivation``) describe a type at lowering, and describe an
instantiation of a template at run time, from the same data and with the same result.

A ``DescriptorTemplate`` is a term whose leaves are parameters, numbered in order of first
occurrence, so templates that differ only in the names of their type variables are equal.

Imports nothing beyond the IR identity leaves.
"""

from __future__ import annotations

import enum
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import assert_never

from agnette.agl.ir.ids import NominalId
from agnette.agl.modules.ids import ModuleId, spell_declaration
from agnette.agl.zones import ParamZone

__all__ = [
    "ArrayTerm",
    "DescriptorTemplate",
    "DictTerm",
    "EnumMember",
    "EnumShape",
    "ExceptionShape",
    "FieldShape",
    "NominalDisplay",
    "NominalShape",
    "NominalTerm",
    "OpaqueTerm",
    "ParamTerm",
    "RecordShape",
    "ScalarKind",
    "ScalarTerm",
    "TraitTerm",
    "TypeTerm",
    "UnitTerm",
    "UnknownTerm",
    "free_nominals",
    "param_indices",
    "render_term",
    "shape_nominals",
    "shape_terms",
    "substitute_params",
]


class ScalarKind(enum.Enum):
    """Leaf wire types (scalars + opaque json passthrough)."""

    TEXT = "text"
    INT = "int"
    DECIMAL = "decimal"
    BOOL = "bool"
    JSON = "json"


@dataclass(frozen=True, slots=True)
class ScalarTerm:
    """A scalar or opaque ``json`` type."""

    kind: ScalarKind


@dataclass(frozen=True, slots=True)
class UnitTerm:
    """The ``unit`` type, which has no wire form."""


@dataclass(frozen=True, slots=True)
class ArrayTerm:
    """``array[elem]``."""

    elem: "TypeTerm"


@dataclass(frozen=True, slots=True)
class DictTerm:
    """``dict[key, value]``."""

    key: "TypeTerm"
    value: "TypeTerm"


@dataclass(frozen=True, slots=True)
class NominalTerm:
    """A record, enum or exception declaration applied to one term per declared parameter."""

    nominal: NominalId
    args: "tuple[TypeTerm, ...]" = ()


@dataclass(frozen=True, slots=True)
class ParamTerm:
    """The ``index``-th parameter of the enclosing declaration or template."""

    index: int


@dataclass(frozen=True, slots=True)
class OpaqueTerm:
    """A type with no wire form that is not a trait (a function, bottom or inference type).

    It can sit in a phantom argument; deriving a wire form for it fails.  ``label`` is its
    display spelling.
    """

    label: str


@dataclass(frozen=True, slots=True)
class TraitTerm:
    """A trait application, identified by the trait's declaration; its arguments are not kept.

    Like :class:`OpaqueTerm` it has no wire form.  ``label`` is its display spelling.
    """

    nominal: NominalId
    label: str


@dataclass(frozen=True, slots=True)
class UnknownTerm:
    """A type no run-time information names, such as a type parameter nothing resolves."""


TypeTerm = (
    ScalarTerm
    | UnitTerm
    | ArrayTerm
    | DictTerm
    | NominalTerm
    | ParamTerm
    | OpaqueTerm
    | TraitTerm
    | UnknownTerm
)


# ---------------------------------------------------------------------------
# Nominal shapes
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class NominalDisplay:
    """How a nominal spells itself: declaring module, scope path and name.

    ``bare`` marks a nominal that spells without its module qualifier.
    """

    name: str
    module_id: ModuleId
    scope_path: tuple[str, ...]
    bare: bool

    @property
    def scoped_name(self) -> str:
        """The scope path and name, ``::``-joined."""
        return "::".join((*self.scope_path, self.name))

    @property
    def qualified_name(self) -> str:
        """The scoped name, module-qualified unless ``bare`` (:func:`spell_declaration`)."""
        return spell_declaration(self.module_id, (*self.scope_path, self.name), bare=self.bare)


@dataclass(frozen=True, slots=True)
class FieldShape:
    """One record or member field.

    ``type`` is a term over the declaring nominal's parameters. ``alias`` and ``aliases``
    are the field's further value-syntax spellings, ``zone`` its parameter zone.
    """

    name: str
    json_name: str
    type: TypeTerm
    zone: ParamZone
    alias: str | None
    aliases: tuple[str, ...]
    has_default: bool
    doc: str | None


@dataclass(frozen=True, slots=True)
class RecordShape:
    """A record, or an enum member.

    ``relevant`` lists the declaration parameters (by position) that reach a field; the
    others are phantom.  ``json_tag`` is the member's ``$case`` tag when the record is an
    enum member, ``exec_result`` marks the host's ``ExecResult`` record.
    """

    display: NominalDisplay
    param_count: int
    relevant: tuple[int, ...]
    fields: tuple[FieldShape, ...]
    alias: str | None
    aliases: tuple[str, ...]
    json_tag: str
    doc: str | None
    exec_result: bool


@dataclass(frozen=True, slots=True)
class EnumMember:
    """One enum member: a record shape applied to terms over the enum's parameters."""

    nominal: NominalId
    args: tuple[TypeTerm, ...]


@dataclass(frozen=True, slots=True)
class EnumShape:
    """An enum.  ``host_agent`` marks the standard library's ``Agent`` enum."""

    display: NominalDisplay
    param_count: int
    relevant: tuple[int, ...]
    members: tuple[EnumMember, ...]
    doc: str | None
    host_agent: bool


@dataclass(frozen=True, slots=True)
class ExceptionShape:
    """An exception, which encodes by its runtime identity alone.

    ``fields`` is every field, inherited ones first, as a name and its closed type term.
    """

    display: NominalDisplay
    fields: tuple[tuple[str, TypeTerm], ...]

    @property
    def param_count(self) -> int:
        """Exceptions take no type parameters."""
        return 0

    @property
    def relevant(self) -> tuple[int, ...]:
        """No parameter reaches a field: there are none."""
        return ()


NominalShape = RecordShape | EnumShape | ExceptionShape


@dataclass(frozen=True, slots=True)
class DescriptorTemplate:
    """The descriptor of a type with ``arity`` leaves, composed from their descriptors.

    ``term`` numbers its parameters ``0..arity-1`` in order of first occurrence.
    """

    term: TypeTerm

    @property
    def arity(self) -> int:
        """The number of distinct parameters of ``term``."""
        return len(set(param_indices(self.term)))


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------


def substitute_params(term: TypeTerm, args: tuple[TypeTerm, ...]) -> TypeTerm:
    """Return *term* with each ``ParamTerm(i)`` replaced by ``args[i]``."""
    match term:
        case ParamTerm(index=index):
            return args[index]
        case ArrayTerm(elem=elem):
            return ArrayTerm(substitute_params(elem, args))
        case DictTerm(key=key, value=value):
            return DictTerm(substitute_params(key, args), substitute_params(value, args))
        case NominalTerm(nominal=nominal, args=nominal_args):
            return NominalTerm(nominal, tuple(substitute_params(arg, args) for arg in nominal_args))
        case ScalarTerm() | UnitTerm() | OpaqueTerm() | TraitTerm() | UnknownTerm():
            return term
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


def member_term(member: EnumMember, args: tuple[TypeTerm, ...]) -> NominalTerm:
    """Return enum *member*'s record under the enum's arguments *args*."""
    return NominalTerm(member.nominal, tuple(substitute_params(arg, args) for arg in member.args))


def param_indices(term: TypeTerm) -> Iterator[int]:
    """Yield the index of every parameter leaf of *term*, in left-to-right order."""
    match term:
        case ParamTerm(index=index):
            yield index
        case ArrayTerm(elem=elem):
            yield from param_indices(elem)
        case DictTerm(key=key, value=value):
            yield from param_indices(key)
            yield from param_indices(value)
        case NominalTerm(args=args):
            for arg in args:
                yield from param_indices(arg)
        case ScalarTerm() | UnitTerm() | OpaqueTerm() | TraitTerm() | UnknownTerm():
            return
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


def free_nominals(term: TypeTerm) -> Iterator[NominalId]:
    """Yield every nominal occurring in *term*, including inside nominal arguments."""
    match term:
        case NominalTerm(nominal=nominal, args=args):
            yield nominal
            for arg in args:
                yield from free_nominals(arg)
        case ArrayTerm(elem=elem):
            yield from free_nominals(elem)
        case DictTerm(key=key, value=value):
            yield from free_nominals(key)
            yield from free_nominals(value)
        case ScalarTerm() | UnitTerm() | ParamTerm() | OpaqueTerm() | TraitTerm() | UnknownTerm():
            return
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


def shape_terms(shape: NominalShape) -> Iterator[TypeTerm]:
    """Yield the terms *shape* is described by: its field types and its members' arguments."""
    match shape:
        case RecordShape(fields=fields):
            for field in fields:
                yield field.type
        case EnumShape(members=members):
            for member in members:
                yield from member.args
        case ExceptionShape(fields=fields):
            for _name, term in fields:
                yield term
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


def shape_nominals(shape: NominalShape) -> Iterator[NominalId]:
    """Yield every nominal *shape* depends on: those in its terms and its enum members."""
    for term in shape_terms(shape):
        yield from free_nominals(term)
    if isinstance(shape, EnumShape):
        for member in shape.members:
            yield member.nominal


def render_term(term: TypeTerm, shapes: Mapping[NominalId, NominalShape]) -> str:
    """Return *term*'s display spelling, as the checker would spell the type.

    An open parameter leaf spells as ``$index``.
    """
    match term:
        case ScalarTerm(kind=kind):
            return kind.value
        case UnitTerm():
            return "unit"
        case OpaqueTerm(label=label) | TraitTerm(label=label):
            return label
        case UnknownTerm():
            return "?"
        case ParamTerm(index=index):
            return f"${index}"
        case ArrayTerm(elem=elem):
            return f"array[{render_term(elem, shapes)}]"
        case DictTerm(key=key, value=value):
            return f"dict[{render_term(key, shapes)}, {render_term(value, shapes)}]"
        case NominalTerm(nominal=nominal, args=args):
            name = shapes[nominal].display.qualified_name
            if not args:
                return name
            return f"{name}[{', '.join(render_term(arg, shapes) for arg in args)}]"
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)
