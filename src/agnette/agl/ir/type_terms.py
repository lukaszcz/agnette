"""Runtime-neutral type terms and nominal shapes.

A *term* is a type as the wire-format derivation sees it, with positional ``ParamTerm``
leaves. Functions and traits retain their children for substitution and display, but have
no wire form. A *display term* is a term that may also name aliases (``AliasTerm``); it only
spells a type. A *shape* describes a nominal declaration, with its field and member types
as terms over its own parameters. The same derivation (``agnette.agl.type_derivation``)
uses these data at lowering and at run time.

A ``DescriptorTemplate`` holds a term and a display term whose leaves are parameters,
numbered in order of first occurrence in the term, so templates that differ only in the names
of their type variables are equal.

Imports only shared vocabulary and IR leaves.
"""

from __future__ import annotations

import enum
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from typing import assert_never

from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.type_spelling import spell_function
from agnette.agl.modules.ids import ModuleId, spell_declaration
from agnette.agl.zones import ParamZone

__all__ = [
    "AliasTerm",
    "ArrayTerm",
    "DescriptorTemplate",
    "DictTerm",
    "EnumMember",
    "EnumShape",
    "ExceptionShape",
    "FieldShape",
    "FunctionTerm",
    "NominalDisplay",
    "NominalFacts",
    "NominalShape",
    "NominalTerm",
    "NominalWorld",
    "OpaqueTerm",
    "ParamTerm",
    "RecordShape",
    "ScalarKind",
    "ScalarTerm",
    "TraitTerm",
    "TypeTerm",
    "UnitTerm",
    "UnknownTerm",
    "canonicalize_data_term",
    "free_nominals",
    "has_params",
    "member_display",
    "member_term",
    "param_indices",
    "render_term",
    "shape_displays",
    "shape_nominals",
    "shape_terms",
    "share_display",
    "substitute_params",
    "term_children",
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
    """A non-wire leaf (bottom or an inference type) with a display spelling."""

    label: str


@dataclass(frozen=True, slots=True)
class FunctionTerm:
    """A function signature, with no wire form."""

    params: "tuple[TypeTerm, ...]"
    result: "TypeTerm"


@dataclass(frozen=True, slots=True)
class TraitTerm:
    """A trait application, with a qualified name but no wire form or nominal shape."""

    nominal: NominalId
    name: str
    args: "tuple[TypeTerm, ...]"


@dataclass(frozen=True, slots=True)
class AliasTerm:
    """An alias application, by the alias's qualified name; only in display terms.

    ``target`` is the display term of the alias's body over the alias's own parameters,
    ``ParamTerm(i)`` for the ``i``-th; substituting ``args`` into it removes this one alias.
    """

    name: str
    args: "tuple[TypeTerm, ...]"
    target: "TypeTerm"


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
    | FunctionTerm
    | TraitTerm
    | AliasTerm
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

    ``type`` is a term over the declaring nominal's parameters and ``display`` its display
    term over the same. ``alias`` and ``aliases`` are the field's further value-syntax
    spellings, ``zone`` its parameter zone.
    """

    name: str
    json_name: str
    type: TypeTerm
    display: TypeTerm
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
    enum member.
    """

    display: NominalDisplay
    param_count: int
    relevant: tuple[int, ...]
    fields: tuple[FieldShape, ...]
    alias: str | None
    aliases: tuple[str, ...]
    json_tag: str
    doc: str | None


@dataclass(frozen=True, slots=True)
class EnumMember:
    """One enum member: a record shape applied to terms over the enum's parameters.

    ``displays`` is the display term of each argument.
    """

    nominal: NominalId
    args: tuple[TypeTerm, ...]
    displays: tuple[TypeTerm, ...]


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

    ``fields`` is every field, inherited ones first, as a name, its closed type term and
    its display term. ``base`` is the exception it extends, ``None`` for the root.
    """

    display: NominalDisplay
    fields: tuple[tuple[str, TypeTerm, TypeTerm], ...]
    base: NominalId | None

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
class NominalFacts:
    """What a declaration allows of a type applying it, type arguments aside.

    A nominal term has a property when the declaration's flag holds, every argument at a
    ``relevant`` position of its shape has it, and every argument at a ``key_params``
    position, which fills a ``dict`` key, is hashable.

    Facts depend on the whole program, an exception lacking a property when any descendant
    does, so they must never be stored per module.
    """

    json_ok: bool
    hashable: bool
    decodable: bool
    key_params: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class NominalWorld:
    """A program's nominals: their shapes and facts."""

    shapes: Mapping[NominalId, NominalShape]
    facts: Mapping[NominalId, NominalFacts]


@dataclass(frozen=True, slots=True)
class DescriptorTemplate:
    """The descriptor of a type with ``arity`` leaves, composed from their descriptors.

    Parameters occur in the term or only in the display, numbered without gaps.
    """

    term: TypeTerm
    display: TypeTerm

    @property
    def arity(self) -> int:
        """The number of distinct parameters of both terms."""
        return len(set(param_indices(self.term)) | set(param_indices(self.display)))


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------


def share_display(term: TypeTerm, display: TypeTerm) -> TypeTerm:
    """Return *display*, as the object *term* if equal, which persisted artifacts store once."""
    return term if display == term else display


def canonicalize_data_term(
    term: TypeTerm,
    shapes: Mapping[NominalId, NominalShape],
    canonicalize: Callable[[TypeTerm], TypeTerm],
    *,
    phantom: TypeTerm = UnitTerm(),
) -> TypeTerm:
    """Erase phantom nominal arguments and canonicalize the remaining data children."""
    match term:
        case ArrayTerm(elem=elem):
            return ArrayTerm(canonicalize(elem))
        case DictTerm(key=key, value=value):
            return DictTerm(canonicalize(key), canonicalize(value))
        case NominalTerm(nominal=nominal, args=args):
            relevant = shapes[nominal].relevant
            return NominalTerm(
                nominal,
                tuple(
                    canonicalize(arg) if i in relevant else phantom for i, arg in enumerate(args)
                ),
            )
        case _:
            return term


def substitute_params(term: TypeTerm, args: tuple[TypeTerm, ...]) -> TypeTerm:
    """Return *term* with each ``ParamTerm(i)`` replaced by ``args[i]``."""
    match term:
        case ParamTerm(index=index):
            return args[index]
        case ArrayTerm(elem=elem):
            return ArrayTerm(substitute_params(elem, args))
        case DictTerm(key=key, value=value):
            return DictTerm(substitute_params(key, args), substitute_params(value, args))
        case NominalTerm() | TraitTerm():
            return replace(term, args=tuple(substitute_params(arg, args) for arg in term.args))
        case AliasTerm():
            return replace(term, args=tuple(substitute_params(arg, args) for arg in term.args))
        case FunctionTerm(params=params, result=result):
            return FunctionTerm(
                tuple(substitute_params(param, args) for param in params),
                substitute_params(result, args),
            )
        case ScalarTerm() | UnitTerm() | OpaqueTerm() | UnknownTerm():
            return term
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


def member_term(member: EnumMember, args: tuple[TypeTerm, ...]) -> NominalTerm:
    """Return enum *member*'s record under the enum's arguments *args*."""
    return NominalTerm(member.nominal, tuple(substitute_params(arg, args) for arg in member.args))


def member_display(member: EnumMember, args: tuple[TypeTerm, ...]) -> NominalTerm:
    """Return :func:`member_term` as a display term, *args* being display terms."""
    return NominalTerm(member.nominal, tuple(substitute_params(d, args) for d in member.displays))


def term_children(term: TypeTerm) -> tuple[TypeTerm, ...]:
    """Return the immediate subterms in spelling order.

    An alias's ``target`` is not one: it is over the alias's parameters, not the term's.
    """
    match term:
        case ArrayTerm(elem=elem):
            return (elem,)
        case DictTerm(key=key, value=value):
            return key, value
        case NominalTerm(args=args) | TraitTerm(args=args) | AliasTerm(args=args):
            return args
        case FunctionTerm(params=params, result=result):
            return (*params, result)
        case ScalarTerm() | UnitTerm() | ParamTerm() | OpaqueTerm() | UnknownTerm():
            return ()
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


def param_indices(term: TypeTerm) -> Iterator[int]:
    """Yield the index of every parameter leaf of *term*, in left-to-right order."""
    if isinstance(term, ParamTerm):
        yield term.index
    for child in term_children(term):
        yield from param_indices(child)


def has_params(term: TypeTerm) -> bool:
    """Whether *term* mentions a parameter, visiting shared subterms only once."""
    pending = [term]
    seen: set[int] = set()
    while pending:
        node = pending.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, ParamTerm):
            return True
        pending.extend(term_children(node))
    return False


def free_nominals(term: TypeTerm) -> Iterator[NominalId]:
    """Yield every shaped nominal occurring in *term*, in arguments and alias targets too."""
    if isinstance(term, NominalTerm):
        yield term.nominal
    elif isinstance(term, AliasTerm):
        yield from free_nominals(term.target)
    for child in term_children(term):
        yield from free_nominals(child)


def shape_terms(shape: NominalShape) -> Iterator[TypeTerm]:
    """Yield the data terms *shape* is described by: field types and members' arguments."""
    match shape:
        case RecordShape(fields=fields):
            for field in fields:
                yield field.type
        case EnumShape(members=members):
            for member in members:
                yield from member.args
        case ExceptionShape(fields=fields):
            for _name, term, _display in fields:
                yield term
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


def shape_displays(shape: NominalShape) -> Iterator[TypeTerm]:
    """Yield the display terms naming :func:`shape_terms`, in the same order."""
    match shape:
        case RecordShape(fields=fields):
            for field in fields:
                yield field.display
        case EnumShape(members=members):
            for member in members:
                yield from member.displays
        case ExceptionShape(fields=fields):
            for _name, _term, display in fields:
                yield display
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


def shape_nominals(shape: NominalShape) -> Iterator[NominalId]:
    """Yield every nominal *shape* depends on.

    Those in its terms and display terms, its enum members and its exception base.
    """
    for term in (*shape_terms(shape), *shape_displays(shape)):
        yield from free_nominals(term)
    if isinstance(shape, EnumShape):
        for member in shape.members:
            yield member.nominal
    if isinstance(shape, ExceptionShape) and shape.base is not None:
        yield shape.base


def render_term(term: TypeTerm, shapes: Mapping[NominalId, NominalShape]) -> str:
    """Return *term*'s display spelling, as the checker would spell the type.

    An open parameter leaf spells as ``$index``.
    """
    match term:
        case ScalarTerm(kind=kind):
            return kind.value
        case UnitTerm():
            return "unit"
        case OpaqueTerm(label=label):
            return label
        case TraitTerm(name=name, args=args):
            return f"{name}[{', '.join(render_term(arg, shapes) for arg in args)}]"
        case FunctionTerm(params=params, result=result):
            return spell_function(
                [render_term(param, shapes) for param in params],
                render_term(result, shapes),
                unary_higher_order=len(params) == 1 and isinstance(params[0], FunctionTerm),
            )
        case AliasTerm(name=name, args=args):
            if not args:
                return name
            return f"{name}[{', '.join(render_term(arg, shapes) for arg in args)}]"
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
