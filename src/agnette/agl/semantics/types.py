"""Shared resolved semantic type model for AgL.

These are *resolved* nominal types distinct from the syntactic ``TypeExpr``
hierarchy in ``agnette.agl.syntax.types``.  Aliases are resolved
to their target — ``TypeAlias`` nodes never appear here; a type records the aliases
it was reached through in ``aliases`` (:class:`AliasRef`, outermost first), which
equality and hashing ignore. :func:`same_identity` and :func:`convertible` compare them.

Type hierarchy
--------------
- ``TextType`` — the ``text`` primitive.
- ``JsonType`` — the ``json`` primitive (any JSON-shaped value).
- ``BoolType`` — the ``bool`` primitive.
- ``IntType`` — the ``int`` primitive (arbitrary-precision integer).
- ``DecimalType`` — the ``decimal`` primitive (exact fixed-point).
- ``ArrayType(elem)`` — ``array[T]``.
- ``DictType(key, value)`` — ``dict[K, V]`` (``K`` must be ``Hashable``, checked
  where the dict is used, not by the parser).
- ``RecordType(name, type_args, module_id, decl_id)`` — a ``record`` nominal
  type handle whose identity is ``decl_id``; field shapes live in the shared
  ``TypeTable`` (``semantics.type_table``), keyed by declaration identity.
- ``EnumType(name, type_args, module_id, decl_id)`` — an ``enum`` nominal type
  handle; variant shapes live in the shared ``TypeTable``.
- ``ExceptionType(name, module_id, decl_id)`` — an exception nominal type
  handle (never generic); field shapes and hierarchy (``abstract``, ``base``)
  live in the shared ``TypeTable``.
- ``TraitType(name, type_args, module_id, decl_id)`` — a trait application
  handle (``Show[int]``); its shape lives in the ``TypeTable`` as a
  ``TraitDef``. It types a trait value, and appears in constraint entries and
  trait goals.
- ``UnitType`` — the ``unit`` type (AgL; single value ``()``).
- ``FunctionType(params, result)`` — a first-class function type (AgL),
  positional only; named/optional arguments are erased from the value type.
- ``TypeVarType(name)`` — a rigid type variable bound by an enclosing generic
  declaration.
- ``InferenceVarType`` — an internal, identity-based flexible
  variable owned by a checker inference region; it is not source-spellable.

``Type`` is the closed union of all semantic types.

Implicit coercion rules
-------------------------------------
``int → decimal`` widening, and absorbing a *scalar* JSON-shaped value into
``json``, are the only implicit type coercions — both are leaf conversions
that never rebuild a structure. Use :func:`is_assignable` to check
assignability with these coercions applied.

Type-kind strings (for format support lookup)
---------------------------------------------
Each ``Type`` exposes a ``kind`` property — a lower-cased string identifying
the type's kind in the ``ir.codecs.CODEC_KINDS`` map.  E.g.
``TextType().kind == "text"``, ``RecordType(...).kind == "record"``.
"""

from __future__ import annotations

import enum as _enum
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from itertools import count, starmap
from operator import is_
from threading import Lock
from typing import Literal, TypeGuard, assert_never, overload

from agnette.agl.ir.reserved_nominals import NO_DECL_ID, RESERVED_ALIAS_IDS, reserved_nominal_id
from agnette.agl.ir.reserved_nominals import require_reserved_nominal_id as _reserved_id
from agnette.agl.ir.type_spelling import spell_function
from agnette.agl.modules.ids import (
    ENTRY_ID,
    RESERVED_ID,
    ModuleId,
    Reader,
    plain_spelling,
    spell_declaration,
)

# ---------------------------------------------------------------------------
# Primitive types (empty frozen dataclasses)
# ---------------------------------------------------------------------------


def _primitive_hash(self: object) -> int:
    """Hash empty types by exact class, matching their dataclass equality."""
    return hash(type(self))


@dataclass(frozen=True, slots=True)
class AliasRef:
    """One alias a type was reached through: its declaration and type arguments.

    ``module_id`` is the declaring module, also for a builtin alias.
    """

    name: str
    module_id: ModuleId
    scope_path: tuple[str, ...]
    decl_id: int
    type_args: tuple[Type, ...] = ()


@dataclass(frozen=True, slots=True)
class _Aliased:
    """What every type variant carries: its aliases, outermost first, ignored by equality."""

    aliases: tuple[AliasRef, ...] = field(default=(), compare=False, kw_only=True)

    def __repr__(self) -> str:
        """Spell the type by its outermost alias, else by its structure."""
        # An alias with no name only marks the type.
        ref = next((ref for ref in self.aliases if ref.name), None)
        if ref is None:
            return self._spell()
        name = spell_nominal(ref.module_id, ref.scope_path, ref.name, ref.decl_id)
        if not ref.type_args:
            return name
        return f"{name}[{', '.join(map(repr, ref.type_args))}]"

    def _spell(self) -> str:
        """Spell the structure of the type."""
        raise NotImplementedError  # pragma: no cover


@dataclass(frozen=True, slots=True, repr=False)
class TextType(_Aliased):
    """The ``text`` built-in type."""

    __hash__ = _primitive_hash

    @property
    def kind(self) -> str:
        return "text"

    def _spell(self) -> str:
        return "text"


@dataclass(frozen=True, slots=True, repr=False)
class JsonType(_Aliased):
    """The ``json`` built-in type (any JSON value)."""

    __hash__ = _primitive_hash

    @property
    def kind(self) -> str:
        return "json"

    def _spell(self) -> str:
        return "json"


@dataclass(frozen=True, slots=True, repr=False)
class BoolType(_Aliased):
    """The ``bool`` built-in type."""

    __hash__ = _primitive_hash

    @property
    def kind(self) -> str:
        return "bool"

    def _spell(self) -> str:
        return "bool"


@dataclass(frozen=True, slots=True, repr=False)
class IntType(_Aliased):
    """The ``int`` built-in type."""

    __hash__ = _primitive_hash

    @property
    def kind(self) -> str:
        return "int"

    def _spell(self) -> str:
        return "int"


@dataclass(frozen=True, slots=True, repr=False)
class DecimalType(_Aliased):
    """The ``decimal`` built-in type (exact fixed-point)."""

    __hash__ = _primitive_hash

    @property
    def kind(self) -> str:
        return "decimal"

    def _spell(self) -> str:
        return "decimal"


# ---------------------------------------------------------------------------
# Parameterised container types
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, repr=False)
class ArrayType(_Aliased):
    """``array[T]`` — a homogeneous array."""

    elem: Type

    @property
    def kind(self) -> str:
        return "array"

    def _spell(self) -> str:
        return f"array[{self.elem!r}]"


@dataclass(frozen=True, slots=True, repr=False)
class DictType(_Aliased):
    """``dict[K, V]``, well-formed for any key type; hashing operations require ``Hashable[K]``."""

    key: Type
    value: Type

    @property
    def kind(self) -> str:
        return "dict"

    def _spell(self) -> str:
        return f"dict[{self.key!r}, {self.value!r}]"


# ---------------------------------------------------------------------------
# Nominal types
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, repr=False)
class RecordType(_Aliased):
    """A ``record`` nominal type handle.

    A ``RecordType`` carries no field data — it is a lightweight handle whose
    identity is the declaration it names (``decl_id``), plus ``type_args`` for
    a generic instantiation. Field types are looked up by handle in the
    shared ``TypeTable`` (``semantics.type_table.TypeTable.record_fields``).
    ``type_args`` holds the resolved type arguments for a generic
    instantiation (empty tuple for non-generic records). ``module_id`` is the
    owning module (defaults to ``ENTRY_ID`` so existing module paths and
    built-in/prelude types are unaffected).

    ``decl_id`` is the identity of the declaration this handle names, or
    ``NO_DECL_ID`` when no declaration identity is attached. It participates
    in equality/hashing alongside ``type_args``, so two declarations sharing
    one name path are distinct types; ``name``/``module_id``/``scope_path``
    remain in equality too — they are consistent with ``decl_id`` for every
    real declaration — and are what resolution and display use.
    """

    name: str
    type_args: tuple[Type, ...] = ()
    module_id: ModuleId = field(default_factory=lambda: ENTRY_ID)
    scope_path: tuple[str, ...] = ()
    decl_id: int = NO_DECL_ID

    @property
    def kind(self) -> str:
        return "record"

    def _spell(self) -> str:
        scoped_name = spell_nominal(self.module_id, self.scope_path, self.name, self.decl_id)
        if self.type_args:
            args_str = ", ".join(repr(a) for a in self.type_args)
            return f"{scoped_name}[{args_str}]"
        return scoped_name


@dataclass(frozen=True, slots=True, repr=False)
class EnumType(_Aliased):
    """An ``enum`` nominal type handle.

    An ``EnumType`` carries no variant data — it is a lightweight handle
    whose identity is the declaration it names (``decl_id``), plus
    ``type_args`` for a generic instantiation. Variant shapes are looked up
    by handle in the shared ``TypeTable``
    (``semantics.type_table.TypeTable.enum_members``). ``type_args`` holds
    the resolved type arguments for a generic instantiation (empty tuple for
    non-generic enums).  ``module_id`` is the owning module (defaults to
    ``ENTRY_ID``).

    ``decl_id`` is the identity of the declaration this handle names, or
    ``NO_DECL_ID`` when no declaration identity is attached. It participates
    in equality/hashing alongside ``type_args``, so two declarations sharing
    one name path are distinct types; ``name``/``module_id``/``scope_path``
    remain in equality too — they are consistent with ``decl_id`` for every
    real declaration — and are what resolution and display use.
    """

    name: str
    type_args: tuple[Type, ...] = ()
    module_id: ModuleId = field(default_factory=lambda: ENTRY_ID)
    scope_path: tuple[str, ...] = ()
    decl_id: int = NO_DECL_ID

    @property
    def kind(self) -> str:
        return "enum"

    def _spell(self) -> str:
        scoped_name = spell_nominal(self.module_id, self.scope_path, self.name, self.decl_id)
        if self.type_args:
            args_str = ", ".join(repr(a) for a in self.type_args)
            return f"{scoped_name}[{args_str}]"
        return scoped_name


@dataclass(frozen=True, slots=True, repr=False)
class ExceptionType(_Aliased):
    """An exception nominal type handle.

    An ``ExceptionType`` carries no field data — it is a lightweight handle
    whose identity is the declaration it names (``decl_id``); exceptions are
    never generic, so there is no ``type_args`` component (unlike
    ``RecordType``/``EnumType``). Field shapes and hierarchy metadata
    (``abstract``, ``base``) are looked up by handle in the shared
    ``TypeTable`` (``semantics.type_table.TypeTable.exception_fields``/
    ``exception_def``). ``module_id`` is the owning module (defaults to
    ``ENTRY_ID``, like ``RecordType``/``EnumType``); a built-in exception no
    source declares carries the reserved sentinel ``RESERVED_ID``, while a
    source ``builtin exception`` of that name — whether in a standard-library
    module or in the program itself — carries its own declaring module.

    The abstract ``Exception`` root is the ``TypeDef`` registered under name
    ``"Exception"`` with ``abstract=True`` and only a ``message`` field. It is
    not constructible; the source catch spelling ``Exception`` is the catch-all form.

    ``decl_id`` is the identity of the declaration this handle names, or
    ``NO_DECL_ID`` when no declaration identity is attached. It participates
    in equality/hashing; ``name``/``module_id``/``scope_path`` remain in
    equality too — they are consistent with ``decl_id`` for every real
    declaration — and are what resolution and display use.
    """

    name: str
    module_id: ModuleId = field(default_factory=lambda: ENTRY_ID)
    scope_path: tuple[str, ...] = ()
    decl_id: int = NO_DECL_ID

    @property
    def kind(self) -> str:
        return "exception"

    def _spell(self) -> str:
        # Built-in exceptions and entry-module exceptions render as bare
        # names; other exceptions follow the record/enum qualification style.
        return spell_nominal(self.module_id, self.scope_path, self.name, self.decl_id)


@dataclass(frozen=True, slots=True, repr=False)
class TraitType(_Aliased):
    """A trait application handle, ``Trait[args]``.

    Like the nominal handles above, it carries no shape: its identity is the
    declaration it names (``decl_id``) plus ``type_args``, and the trait's
    parameters and supertraits live in the shared ``TypeTable`` (``TraitDef``).
    ``name``/``module_id``/``scope_path`` are consistent with ``decl_id`` and
    serve resolution and display. A builtin trait's handle always carries its
    reserved identity (``ir.reserved_nominals.RESERVED_TRAIT_IDS``), whether or
    not a ``builtin trait`` declaration is loaded.
    """

    name: str
    type_args: tuple[Type, ...] = ()
    module_id: ModuleId = field(default_factory=lambda: ENTRY_ID)
    scope_path: tuple[str, ...] = ()
    decl_id: int = NO_DECL_ID

    def __eq__(self, other: object) -> bool:
        """Trait types are exact: their arguments are equal in aliases too."""
        if not isinstance(other, TraitType):
            return NotImplemented
        return _nominal_identity(self) == _nominal_identity(other) and all(
            map(same_identity, self.type_args, other.type_args)
        )

    @property
    def kind(self) -> str:
        return "trait"

    def _spell(self) -> str:
        scoped_name = spell_nominal(self.module_id, self.scope_path, self.name, self.decl_id)
        args_str = ", ".join(repr(a) for a in self.type_args)
        return f"{scoped_name}[{args_str}]"


# ---------------------------------------------------------------------------
# AgL value types
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, repr=False)
class UnitType(_Aliased):
    """The ``unit`` type — has a single value written ``()``.

    Side-effecting expressions (``print``, ``:=``, ``if`` with no ``else``,
    loops) yield ``unit``.
    """

    __hash__ = _primitive_hash

    @property
    def kind(self) -> str:
        return "unit"

    def _spell(self) -> str:
        return "unit"


@dataclass(frozen=True, slots=True, repr=False)
class FunctionType(_Aliased):
    """A first-class function value type.

    Positional only — named and optional argument information is erased from
    the value type. The semantic type descriptor compares structurally by its
    frozen ``params`` tuple and ``result`` field; AgL function values cannot
    be compared with ``==`` or ``!=``.

    ``params``  — positional parameter types, in declaration order.
    ``result``  — the function's return type.
    """

    params: tuple[Type, ...]
    result: Type

    @property
    def kind(self) -> str:
        return "function"

    def _spell(self) -> str:
        return spell_function(
            [repr(param) for param in self.params],
            repr(self.result),
            unary_higher_order=len(self.params) == 1
            and isinstance(self.params[0], FunctionType)
            and not self.params[0].aliases,
        )


@dataclass(frozen=True, slots=True, repr=False)
class BottomType(_Aliased):
    """Internal bottom type for ``raise`` expressions.

    Assignable to ANY target; nothing is assignable to it except itself.
    Not JSON-shaped, not comparable, not user-writable (no TypeExpr yields it).
    """

    __hash__ = _primitive_hash

    @property
    def kind(self) -> str:
        return "bottom"

    def _spell(self) -> str:
        return "bottom"


#: Prefix of the private rigid name a receiver-prefix ``_`` wildcard slot is
#: renamed to (see ``typecheck.function_inference._method_type_parameter_name``);
#: :meth:`TypeVarType.__repr__` renders any such name back as ``_``.
METHOD_TYPE_SLOT_PREFIX = "__method_type_slot_"


@dataclass(frozen=True, slots=True, repr=False)
class TypeVarType(_Aliased):
    """A rigid type variable bound by an enclosing generic declaration.

    ``TypeVarType`` is used during type resolution and type checking of
    generic definitions.  It is never user-visible at the value level
    — generic instantiation substitutes all type variables before a value
    is constructed.

    Capability notes:
    - Never JSON-shaped, and never
      convertible to ``json``: a cast is compiled once with type arguments
      erased, so the conversion could not know what the variable stands for
      (``semantics.type_table.is_json_convertible``).
    - Comparable only when the declaration's constraint block gives it ``Eq``
      or ``Hashable`` (``semantics.traits.solve_goal``).
    - Assignable only to an identical ``TypeVarType`` (same name); ``json``
      does NOT absorb it; ``BottomType`` is still assignable to it.
    """

    name: str

    @property
    def kind(self) -> str:
        return "typevar"

    def _spell(self) -> str:
        return "_" if self.name.startswith(METHOD_TYPE_SLOT_PREFIX) else self.name


_inference_var_ids = count()


@dataclass(frozen=True, slots=True, repr=False)
class InferenceVarType(_Aliased):
    """An internal flexible type variable identified by a fresh solver id.

    Unlike rigid :class:`TypeVarType`, it is never emitted from checking. A
    diagnostic spells it :data:`ELIDED`: a part not known yet.
    """

    _id: int = field(default_factory=lambda: next(_inference_var_ids), kw_only=True, repr=False)

    @property
    def kind(self) -> str:
        return "inferencevar"

    def _spell(self) -> str:
        return ELIDED


# Closed union of all semantic types.
Type = (
    TextType
    | JsonType
    | BoolType
    | IntType
    | DecimalType
    | ArrayType
    | DictType
    | RecordType
    | EnumType
    | ExceptionType
    | TraitType
    | UnitType
    | FunctionType
    | BottomType
    | TypeVarType
    | InferenceVarType
)

# A checked program's semantic type: checking solves every inference variable away.
CheckedType = (
    TextType
    | JsonType
    | BoolType
    | IntType
    | DecimalType
    | ArrayType
    | DictType
    | RecordType
    | EnumType
    | ExceptionType
    | UnitType
    | FunctionType
    | BottomType
    | TypeVarType
)


@dataclass(frozen=True, slots=True)
class TypeTemplate:
    """Resolved semantic type template with its declared inference variables."""

    template: Type
    type_params: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TypeTemplateMatch:
    """One-sided type parameter bindings, exact unless used for pruning."""

    bindings: tuple[tuple[str, Type], ...]


_NOMINAL_HANDLES = (RecordType, EnumType, TraitType)


def _nominal_identity(t: RecordType | EnumType | TraitType) -> tuple[object, ...]:
    return (t.name, t.module_id, t.scope_path, t.decl_id)


def child_pairs(left: Type, right: Type) -> list[tuple[Type, Type]] | None:
    """Pair the children of *left* and *right* when both share one constructor, else ``None``.

    The constructor includes nominal identity (module, scope, name, ``decl_id``).
    """
    if type(left) is not type(right):
        return None
    left_children, right_children = type_children(left), type_children(right)
    if not left_children and not right_children:
        return [] if left == right else None
    if len(left_children) != len(right_children):
        return None
    if (
        isinstance(left, _NOMINAL_HANDLES)
        and isinstance(right, _NOMINAL_HANDLES)
        and _nominal_identity(left) != _nominal_identity(right)
    ):
        return None
    return list(zip(left_children, right_children, strict=True))


def types_can_unify(
    left: Type,
    right: Type,
    *,
    left_params: Collection[str] = (),
    right_params: Collection[str] = (),
    exact_aliases: bool = False,
) -> bool:
    """Test structural equality under local assignments to inference variables.

    Declared parameters are freshened apart on each side; other rigid variables
    remain constants. No assignments escape the test. With *exact_aliases*, equality
    includes aliases at every position, a variable reached through aliases standing
    for what is behind them.
    """
    if left_params:
        left = substitute(left, {name: InferenceVarType() for name in left_params})
    if right_params:
        right = substitute(right, {name: InferenceVarType() for name in right_params})
    bindings: dict[InferenceVarType, Type] = {}

    def resolve(part: Type) -> Type:
        while isinstance(part, InferenceVarType) and part in bindings:
            part = prepend_aliases(bindings[part], part.aliases)
        return part

    def occurs(variable: InferenceVarType, part: Type) -> bool:
        part = resolve(part)
        arguments = [arg for ref in part.aliases if exact_aliases for arg in ref.type_args]
        return part == variable or any(
            occurs(variable, child) for child in (*type_children(part), *arguments)
        )

    def unify_chains(a: tuple[AliasRef, ...], b: tuple[AliasRef, ...]) -> bool:
        return len(a) == len(b) and all(
            alias_declaration(x) == alias_declaration(y)
            and all(map(unify, x.type_args, y.type_args))
            for x, y in zip(a, b)
        )

    def behind(chain: tuple[AliasRef, ...], part: Type) -> Type | None:
        """What *part* is behind the outer aliases *chain*, if it starts with them."""
        if not exact_aliases:
            return part
        if not unify_chains(chain, part.aliases[: len(chain)]):
            return None
        return with_aliases(part, part.aliases[len(chain) :])

    def unify(a: Type, b: Type) -> bool:
        a, b = resolve(a), resolve(b)
        if same_identity(a, b) if exact_aliases else a == b:
            return True
        for variable, other in ((a, b), (b, a)):
            if isinstance(variable, InferenceVarType):
                rest = behind(variable.aliases, other)
                if rest is None:
                    continue
                if rest == variable:
                    return not (exact_aliases and rest.aliases)
                if occurs(variable, rest):
                    return False
                bindings[variable] = rest
                return True
        if exact_aliases and not unify_chains(a.aliases, b.aliases):
            return False
        pairs = child_pairs(a, b)
        return pairs is not None and all(unify(x, y) for x, y in pairs)

    return unify(left, right)


def match_type_template(
    pattern: Type,
    actual: Type,
    params: Collection[str],
    *,
    require_all_bound: bool = True,
    allow_unknown_actual: bool = False,
) -> TypeTemplateMatch | None:
    """Match *pattern* one-way against *actual*, binding the type variables named in *params*.

    The walk is the shared child walk, so every constructor (traits included) is
    covered; heads are equal only with identical nominal identity. Other type
    variables are constants. A repeated parameter must meet equal types. The
    result is ordered like *params*; with *require_all_bound* every one must be
    bound, otherwise unbound ones are omitted. With *allow_unknown_actual*,
    skip unknown actual subtrees and retain only the first requirement for each
    parameter: the result is for pruning, not for solving.
    """
    inferred: dict[str, Type] = {}

    def visit(left: Type, right: Type) -> bool:
        if allow_unknown_actual and isinstance(right, InferenceVarType):
            return True
        if isinstance(left, TypeVarType) and left.name in params:
            previous = inferred.setdefault(left.name, right)
            if allow_unknown_actual:
                return True
            if previous != right:
                return False
            inferred[left.name] = join_aliases(previous, right)
            return True
        pairs = child_pairs(left, right)
        return pairs is not None and all(visit(a, b) for a, b in pairs)

    if not visit(pattern, actual):
        return None
    if require_all_bound and any(name not in inferred for name in params):
        return None
    return TypeTemplateMatch(tuple((name, inferred[name]) for name in params if name in inferred))


def match_nominal_owner_template(
    template: TypeTemplate, concrete: Type
) -> TypeTemplateMatch | None:
    """Match a nominal owner template while permitting uninferred phantom parameters.

    Every declared parameter occurring in the template is always matched as
    an inference variable, never by name equality against ``concrete``: a
    rigid variable in ``concrete`` that happens to share a declared
    parameter's name (for example a generic caller's own ``T``) must bind
    that parameter, not be mistaken for the template's own occurrence of it.
    A declared parameter that does not occur in the template is phantom and
    stays unbound; if none occur, the two types must match exactly.
    """
    occurring = free_type_vars(template.template)
    parameters = tuple(parameter for parameter in template.type_params if parameter in occurring)
    return match_type_template(template.template, concrete, parameters)


def type_children(t: Type) -> tuple[Type, ...]:
    """Return *t*'s direct structural children, if any.

    This is the single constructor walk shared by type traversals. Nominal
    handles expose only their explicit type arguments; their declaration
    shapes remain owned by ``TypeTable`` and are never expanded here.
    """
    match t:
        case ArrayType(elem=elem):
            return (elem,)
        case DictType(key=key, value=value):
            return (key, value)
        case FunctionType(params=params, result=result):
            return (*params, result)
        case (
            RecordType(type_args=type_args)
            | EnumType(type_args=type_args)
            | TraitType(type_args=type_args)
        ):
            return type_args
        case (
            TextType()
            | JsonType()
            | BoolType()
            | IntType()
            | DecimalType()
            | ExceptionType()
            | UnitType()
            | BottomType()
            | TypeVarType()
            | InferenceVarType()
        ):
            return ()
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


def iter_type(t: Type) -> Iterator[Type]:
    """Yield *t* and every nested structural type in pre-order."""
    yield t
    for child in type_children(t):
        yield from iter_type(child)


def iter_distinct_types(t: Type, *, alias_args: bool = False) -> Iterator[Type]:
    """Yield *t* and every nested structural type, each distinct object once.

    Linear in the shared-subterm graph where :func:`iter_type` is linear in the tree it unfolds to.
    With *alias_args*, also enter the type arguments of every alias.
    """
    seen: set[int] = set()
    pending = [t]
    while pending:
        node = pending.pop()
        if id(node) not in seen:
            seen.add(id(node))
            yield node
            pending.extend(type_children(node))
            if alias_args:
                for ref in node.aliases:
                    pending.extend(ref.type_args)


def iter_displayed_types(t: Type) -> Iterator[Type]:
    """Yield *t* and every type its spelling names, in pre-order.

    An aliased type is spelled by its outermost alias, so only that alias's arguments
    are entered.
    """
    yield t
    for part in t.aliases[0].type_args if t.aliases else type_children(t):
        yield from iter_displayed_types(part)


def spelled_declaration(t: Type) -> int | None:
    """The identity of the declaration the spelling of *t* itself names, if it names one."""
    if t.aliases:
        return t.aliases[0].decl_id
    if isinstance(t, (RecordType, EnumType, ExceptionType, TraitType)):
        return t.decl_id
    return None


def iter_nominal_types(t: Type) -> Iterator[RecordType | EnumType | ExceptionType]:
    """Yield every nominal handle reachable from *t*, including *t* itself."""
    for part in iter_type(t):
        if isinstance(part, (RecordType, EnumType, ExceptionType)):
            yield part


def replace_type_children(t: Type, children: tuple[Type, ...]) -> Type:
    """Return *t* rebuilt with its direct structural *children*, keeping its aliases."""
    match t:
        case ArrayType():
            return ArrayType(children[0], aliases=t.aliases)
        case DictType():
            return DictType(children[0], children[1], aliases=t.aliases)
        case FunctionType(params=params):
            return FunctionType(children[: len(params)], children[-1], aliases=t.aliases)
        case RecordType(name=name, module_id=module_id, scope_path=scope_path, decl_id=decl_id):
            return RecordType(
                name=name,
                type_args=children,
                module_id=module_id,
                scope_path=scope_path,
                decl_id=decl_id,
                aliases=t.aliases,
            )
        case EnumType(name=name, module_id=module_id, scope_path=scope_path, decl_id=decl_id):
            return EnumType(
                name=name,
                type_args=children,
                module_id=module_id,
                scope_path=scope_path,
                decl_id=decl_id,
                aliases=t.aliases,
            )
        case TraitType(name=name, module_id=module_id, scope_path=scope_path, decl_id=decl_id):
            return TraitType(
                name=name,
                type_args=children,
                module_id=module_id,
                scope_path=scope_path,
                decl_id=decl_id,
                aliases=t.aliases,
            )
        case (
            TextType()
            | JsonType()
            | BoolType()
            | IntType()
            | DecimalType()
            | ExceptionType()
            | UnitType()
            | BottomType()
            | TypeVarType()
            | InferenceVarType()
        ):
            return t
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


def with_aliases[T: Type](t: T, aliases: tuple[AliasRef, ...]) -> T:
    """Return *t* carrying exactly *aliases*; an inference variable keeps its identity."""
    return t if aliases is t.aliases else replace(t, aliases=aliases)


def prepend_aliases[T: Type](t: T, outer: tuple[AliasRef, ...]) -> T:
    """Return *t* reached through the *outer* aliases, ahead of its own."""
    return with_aliases(t, outer + t.aliases) if outer else t


def _map_ref(ref: AliasRef, f: Callable[[Type], Type]) -> AliasRef:
    args = tuple(map(f, ref.type_args))
    if all(map(is_, args, ref.type_args)):
        return ref
    return replace(ref, type_args=args)


def map_type_parts(t: Type, f: Callable[[Type], Type]) -> Type:
    """Return *t* with *f* applied to its children and alias arguments, or *t* if unchanged.

    ``map`` adds no frame, so a recursive *f* spends two per level of *t*.
    """
    children = type_children(t)
    if not children and not t.aliases:
        return t
    mapped = tuple(map(f, children))
    result = t
    if not all(map(is_, mapped, children)):
        result = replace_type_children(t, mapped)
    if t.aliases:
        refs = tuple(_map_ref(ref, f) for ref in t.aliases)
        if not all(map(is_, refs, t.aliases)):
            result = with_aliases(result, refs)
    return result


def has_aliases(t: Type) -> bool:
    """Whether any part of *t* carries an alias.

    Unfolds shared parts like hashing *t*, which an alias-free cache key costs anyway.
    """
    if t.aliases:
        return True
    # Inference asks on every constraint: leaves answer without a child walk.
    if type(t) in _INFERENCE_VARIABLE_LEAVES:
        return False
    return any(map(has_aliases, type_children(t)))


class _BottomUp:
    """Apply *step* bottom-up to every node, alias arguments included, each distinct object once.

    A recursive closure would be a reference cycle, left to the garbage collector.
    """

    __slots__ = ("_done", "_step")

    def __init__(self, step: Callable[[Type], Type]) -> None:
        self._step = step
        self._done: dict[int, Type] = {}

    def __call__(self, node: Type) -> Type:
        known = self._done.get(id(node))
        if known is None:
            known = self._done[id(node)] = self._step(map_type_parts(node, self))
        return known


@dataclass(frozen=True, slots=True)
class InternedTypeId:
    """The identity of a type interned by a :class:`TypePool`."""

    token: int


class TypePool:
    """Intern types equal in structure and aliases without unfolding shared subterms."""

    def __init__(self) -> None:
        self._by_shape: dict[tuple[Type, tuple[int, ...], tuple[object, ...]], Type] = {}
        # Retain each input so its id cannot be reused while it is in the pool.
        self._by_id: dict[int, tuple[Type, Type]] = {}

    def intern(self, t: Type) -> Type:
        return self._intern(t, self._by_id)

    def _intern(self, t: Type, memo: dict[int, tuple[Type, Type]]) -> Type:
        """Intern *t*, remembering each input node by identity in *memo*."""
        known = self._by_id.get(id(t)) or memo.get(id(t))
        if known is not None:
            return known[1]
        children = tuple(self._intern(child, memo) for child in type_children(t))
        refs: tuple[AliasRef, ...] = ()
        if t.aliases:
            of = partial(self._intern, memo=memo)
            refs = tuple(_map_ref(ref, of) for ref in t.aliases)
        # Shallow keys hash the node's shape and the identities of its canonical parts.
        blank = replace_type_children(t, tuple(UnitType() for _ in children))
        shape = (
            blank,
            tuple(id(child) for child in children),
            tuple((alias_declaration(ref), tuple(map(id, ref.type_args))) for ref in refs)
            if refs
            else (),
        )
        interned = self._by_shape.get(shape)
        if interned is None:
            interned = with_aliases(replace_type_children(t, children), refs)
            self._by_shape[shape] = interned
            self._by_id[id(interned)] = (interned, interned)
        memo[id(t)] = (t, interned)
        return interned

    def identity(self, interned: Type) -> InternedTypeId:
        return InternedTypeId(id(interned))

    def exact_key[T: Type](self, t: T) -> T | InternedTypeId:
        """Return a key equal for types alike in structure and aliases.

        An alias-free type is its own key. The pool retains only canonical nodes, never *t*.
        """
        if has_aliases(t):
            return self.identity(self._intern(t, {}))
        return t


def drop_aliases_mentioning(t: Type, leaf: Callable[[Type], bool]) -> Type:
    """Return *t* without the aliases, at any depth, whose arguments mention a *leaf* node.

    An argument mentions what remains of it once its own such aliases are dropped.
    """
    # Ids of rebuilt nodes mentioning a leaf; ``transform_type`` keeps each one alive.
    mentioning: set[int] = set()

    def drop(node: Type) -> Type:
        kept = tuple(
            ref for ref in node.aliases if not any(id(arg) in mentioning for arg in ref.type_args)
        )
        if len(kept) != len(node.aliases):
            node = with_aliases(node, kept)
        if leaf(node) or any(
            id(part) in mentioning
            for part in (*type_children(node), *(arg for ref in kept for arg in ref.type_args))
        ):
            mentioning.add(id(node))
        return node

    return transform_type(t, drop)


def transform_type(t: Type, transform: Callable[[Type], Type]) -> Type:
    """Recursively rebuild *t*, applying ``transform`` bottom-up to every node.

    Alias arguments are transformed too. A subterm shared in *t* is transformed
    once and stays shared in the result.
    """
    return _BottomUp(transform)(t)


def _reserved_or_absent(name: str) -> int:
    """Return *name*'s reserved declaration identity, or ``NO_DECL_ID``."""
    reserved = reserved_nominal_id(name)
    return NO_DECL_ID if reserved is None else reserved


def reroot_type(
    t: Type,
    prefix: tuple[str, ...],
    remap_module: tuple[ModuleId, ModuleId] | None = None,
) -> Type:
    """Return *t* re-rooted onto a canonical frame, for shape comparison.

    A declaration inside a named scope region resolves its own nominal
    references (a record/enum field, an exception's base) under that same
    region path. Comparing such a reference against a canonical shape defined
    at scope path ``()`` therefore needs the two re-rooted onto the same
    frame first: this strips *prefix* from a ``RecordType``/``EnumType``/
    ``ExceptionType`` node's ``scope_path`` wherever it starts with *prefix*,
    leaving every other node (including a nominal reference declared
    elsewhere, whose ``scope_path`` does not start with *prefix*) unchanged.

    *remap_module*, when given as ``(from_module, to_module)``, additionally
    rewrites a nominal handle's ``module_id`` from *from_module* to
    *to_module* wherever it matches — a reference naming a sibling declared
    in the same module as the declaration being re-rooted names *that*
    declaration's own module, which must map onto the canonical shape's
    module the same way; a reference to a type from any other module is left
    alone, so a genuine cross-module mismatch is still rejected. The two
    adjustments are independent: a handle already at scope path ``()`` still
    needs its module remapped, and a handle outside *prefix* still needs
    nothing stripped. Callers that only need the scope-path adjustment (an
    empty *prefix* has nothing to strip) omit *remap_module*.

    A reference's ``decl_id`` denotes the *specific* declaration it names,
    which necessarily differs between an arbitrary declaration and the
    canonical reserved one being compared against, even when the two
    denote the same host type. So whenever a reference's ``module_id`` is
    remapped onto the canonical module, its ``decl_id`` is normalized too: to
    the reserved identity for its name when that name is a host-known
    reserved nominal (the canonical shape's own handles carry exactly that
    identity), or to ``NO_DECL_ID`` otherwise. A reference whose module is
    left alone keeps its ``decl_id`` unchanged.
    """

    def strip(node: Type) -> Type:
        if not isinstance(node, (RecordType, EnumType, ExceptionType)):
            return node
        scope_path = node.scope_path
        module_id = node.module_id
        decl_id = node.decl_id
        if scope_path[: len(prefix)] == prefix:
            scope_path = scope_path[len(prefix) :]
        if remap_module is not None and module_id == remap_module[0]:
            module_id = remap_module[1]
            decl_id = _reserved_or_absent(node.name)
        if (
            scope_path == node.scope_path
            and module_id == node.module_id
            and decl_id == node.decl_id
        ):
            return node
        return replace(node, scope_path=scope_path, module_id=module_id, decl_id=decl_id)

    return transform_type(t, strip)


# ---------------------------------------------------------------------------
# Assignability helpers
# ---------------------------------------------------------------------------


_SCALAR_JSON_SHAPED_TYPES: tuple[type[Type], ...] = (
    TextType,
    JsonType,
    BoolType,
    IntType,
    DecimalType,
)


def is_scalar_json_shaped(value_type: Type) -> bool:
    """Return ``True`` if ``value_type`` is a *scalar* JSON-shaped type.

    The scalar JSON-shaped types are ``null``/``json``, ``bool``, ``int``,
    ``decimal``, and ``text`` — the leaf types an implicit coercion may absorb
    into a ``json`` slot without rebuilding any structure. ``array``/``dict``
    are not scalar: absorbing one into ``json`` would require rebuilding the
    whole container, which is an implicit deep copy, so it requires an explicit
    ``as json`` cast instead.
    """
    return isinstance(value_type, _SCALAR_JSON_SHAPED_TYPES)


def is_assignable(value_type: Type, target_type: Type) -> bool:
    """Return ``True`` if ``value_type`` is assignable to ``target_type``.

    Implicit coercions:

    1. ``int → decimal`` widening.
    2. ``json`` accepts any *scalar* JSON-shaped value (rule 3): ``null``/
       ``json``, ``bool``, ``int``, ``decimal``, ``text``. An ``array`` or
       ``dict`` source — even one that is JSON-shaped — is rejected here: an
       implicit coercion never rebuilds a structure, so absorbing a container
       into ``json`` requires an explicit ``as json`` cast. Records/enums/
       exceptions are rejected outright (not JSON-shaped at all).

    All other assignments require structural equality and :func:`convertible` aliases.

    AgL: ``UnitType`` and ``FunctionType`` assignability is
    exact-only — no widening and no variance.  The
    ``value_type == target_type`` check below handles them; ``FunctionType``
    uses structural tuple equality on ``params`` + ``result``.

    AgL: ``BottomType`` (the type of ``raise``) is assignable to any target.
    """
    # Bottom type is assignable to any target (raise can appear anywhere).
    if isinstance(value_type, BottomType):
        return True
    if value_type == target_type:
        return convertible(value_type, target_type)
    # Single scalar coercion: int can widen to decimal, through an alias on one side only.
    if isinstance(value_type, IntType) and isinstance(target_type, DecimalType):
        return not (value_type.aliases and target_type.aliases)
    # json accepts a scalar JSON-shaped value only; array/dict sources require
    # an explicit `as json` cast (see is_scalar_json_shaped).
    if isinstance(target_type, JsonType):
        return is_scalar_json_shaped(value_type)
    return False


# ---------------------------------------------------------------------------
# Alias identity
# ---------------------------------------------------------------------------


def alias_declaration(ref: AliasRef) -> tuple[object, ...]:
    """What names *ref*'s declaration; a builtin alias is one in whichever module declares it."""
    return (ref.name, ref.decl_id)


def exact_arguments(node: Type) -> bool:
    """Whether the alias chains within *node*'s arguments are compared exactly, at any depth."""
    return isinstance(node, TraitType)


class _Matcher:
    """A memoised comparison of structural equality and, unless *chains* are ignored, of the
    alias chains at every position, aligned from the target end: one is a suffix of the other
    ("suffix"), the second of the first ("expansion"), or they are equal ("exact").

    Chain entries match if they name one declaration and their arguments compare the same way.
    Unless chains are ignored, those under :func:`exact_arguments` are compared "exact".
    """

    __slots__ = ("_chains", "_known")

    def __init__(self, chains: Literal["ignored", "suffix", "expansion", "exact"]) -> None:
        self._chains = chains
        self._known: dict[tuple[int, int], bool] = {}

    def __call__(self, a: Type, b: Type) -> bool:
        if a is b:
            return True
        result = self._known.get((id(a), id(b)))
        if result is None:
            pairs = child_pairs(a, b)
            of = self
            if exact_arguments(a) and self._chains in ("suffix", "expansion"):
                of = _Matcher("exact")
            result = self._known[id(a), id(b)] = (
                pairs is not None
                and (self._chains == "ignored" or self.chains_agree(a.aliases, b.aliases))
                and all(starmap(of, pairs))
            )
        return result

    def chains_agree(self, a: tuple[AliasRef, ...], b: tuple[AliasRef, ...]) -> bool:
        if (self._chains == "exact" and len(a) != len(b)) or (
            self._chains == "expansion" and len(b) > len(a)
        ):
            return False
        return all(
            alias_declaration(x) == alias_declaration(y)
            and all(map(self, x.type_args, y.type_args))
            for x, y in zip(reversed(a), reversed(b))
        )


def same_identity(left: Type, right: Type) -> bool:
    """Whether the types are structurally equal with equal aliases at every position."""
    return _Matcher("exact")(left, right)


def convertible(left: Type, right: Type) -> bool:
    """Whether the types are structurally equal and, at every position, one is defined from
    the other: chains are aligned from the target end and one is a suffix of the other."""
    return _Matcher("suffix")(left, right)


def expands_to(source: Type, expansion: Type) -> bool:
    """Whether *expansion* is *source* with none, some or all of its aliases expanded."""
    return _Matcher("expansion")(source, expansion)


def chains_convertible(left: tuple[AliasRef, ...], right: tuple[AliasRef, ...]) -> bool:
    """Whether one alias chain is a suffix of the other, as :func:`convertible` requires."""
    return _Matcher("suffix").chains_agree(left, right)


def chains_identical(left: tuple[AliasRef, ...], right: tuple[AliasRef, ...]) -> bool:
    """Whether the alias chains are equal, as an exact position requires."""
    return _Matcher("exact").chains_agree(left, right)


class _Joiner:
    """The memoised walk of :func:`join_aliases`."""

    __slots__ = ("_joined", "_same_structure")

    def __init__(self) -> None:
        self._joined: dict[tuple[int, int], Type] = {}
        self._same_structure = _Matcher("ignored")

    def __call__(self, a: Type, b: Type) -> Type:
        if a is b:
            return a
        known = self._joined.get((id(a), id(b)))
        if known is None:
            children = tuple(map(self, type_children(a), type_children(b)))
            # The longest common suffix of the two chains, arguments joined.
            common: list[AliasRef] = []
            for x, y in matching_alias_refs(a.aliases, b.aliases):
                if not all(map(self._same_structure, x.type_args, y.type_args)):
                    break
                args = tuple(map(self, x.type_args, y.type_args))
                if not all(
                    convertible(original, joined)
                    for originals in (x.type_args, y.type_args)
                    for original, joined in zip(originals, args)
                ):
                    break
                common.append(replace(x, type_args=args))
            known = with_aliases(replace_type_children(a, children), tuple(reversed(common)))
            self._joined[id(a), id(b)] = known
        return known


def join_aliases(left: Type, right: Type) -> Type:
    """Join two structurally equal types to their closest common ancestor.

    Each position keeps the longest common chain suffix, joining the arguments of
    matching entries: those naming one declaration with structurally equal arguments.
    """
    return _Joiner()(left, right)


def matching_alias_refs(
    left: tuple[AliasRef, ...], right: tuple[AliasRef, ...]
) -> Iterator[tuple[AliasRef, AliasRef]]:
    """Pair the entries of two chains, from the target end, while they name one declaration."""
    for x, y in zip(reversed(left), reversed(right)):
        if alias_declaration(x) != alias_declaration(y):
            return
        yield x, y


def strip_alias_wrappers(
    chain: tuple[AliasRef, ...], wrappers: tuple[AliasRef, ...]
) -> tuple[AliasRef, ...]:
    """Return *chain* without *wrappers*, if it begins with the same declarations."""
    head = chain[: len(wrappers)]
    if len(head) == len(wrappers) and tuple(map(alias_declaration, head)) == tuple(
        map(alias_declaration, wrappers)
    ):
        return chain[len(wrappers) :]
    return chain


def _unaliased(node: Type) -> Type:
    return with_aliases(node, ()) if node.aliases else node


def expand_aliases(t: Type) -> Type:
    """Return *t* without aliases at any depth."""
    return _BottomUp(_unaliased)(t)


def expanded_spelling(t: Type) -> str:
    """Spell *t* with aliases expanded, for orders and texts that depend on structure alone."""
    return repr(expand_aliases(t))


# ---------------------------------------------------------------------------
# Generic type helpers
# ---------------------------------------------------------------------------


def free_type_vars(t: Type, *, alias_args: bool = False) -> frozenset[str]:
    """Collect free rigid source type-variable names in *t*.

    With *alias_args*, also those only the arguments of its aliases mention.
    """
    return frozenset(
        node.name
        for node in iter_distinct_types(t, alias_args=alias_args)
        if isinstance(node, TypeVarType)
    )


def significant_type_vars(t: Type) -> frozenset[str]:
    """The type variables that tell instances of *t* apart.

    Those only alias arguments mention count under :func:`exact_arguments`.
    """
    return free_type_vars(t).union(
        *(
            free_type_vars(child, alias_args=True)
            for node in iter_distinct_types(t)
            if exact_arguments(node)
            for child in type_children(node)
        )
    )


def fresh_type_var(name: str, taken: Collection[str]) -> str:
    """Return *name*, primed until it is not among the *taken* type-variable names."""
    while name in taken:
        name += "'"
    return name


@overload
def substitute(t: FunctionType, subst: Mapping[str, Type]) -> FunctionType: ...


@overload
def substitute(t: RecordType, subst: Mapping[str, Type]) -> RecordType: ...


@overload
def substitute(t: TraitType, subst: Mapping[str, Type]) -> TraitType: ...


@overload
def substitute(t: Type, subst: Mapping[str, Type]) -> Type: ...


def substitute(t: Type, subst: Mapping[str, Type]) -> Type:
    """Capture-free substitution of rigid ``TypeVarType`` names only.

    Only a type variable is replaced wholesale, so a function stays a function,
    a record a record and a trait application a trait application. The replacement
    is reached through the variable's aliases, whose arguments are substituted too.
    A subterm shared in *t* is rewritten once and stays shared in the result.
    """

    def replace_rigid(node: Type) -> Type:
        if isinstance(node, TypeVarType):
            replacement = subst.get(node.name)
            if replacement is not None:
                return prepend_aliases(replacement, node.aliases)
        return node

    return _BottomUp(replace_rigid)(t)


def contains_type_var(t: Type) -> bool:
    """Return whether *t* contains a rigid source declaration variable."""
    return any(isinstance(node, TypeVarType) for node in iter_distinct_types(t))


_INFERENCE_VARIABLE_LEAVES = frozenset(
    (
        TextType,
        JsonType,
        BoolType,
        IntType,
        DecimalType,
        ExceptionType,
        UnitType,
        BottomType,
        TypeVarType,
        InferenceVarType,
    )
)
_INFERENCE_VARIABLE_CACHE: OrderedDict[int, tuple[Type, bool]] = OrderedDict()
_INFERENCE_VARIABLE_CACHE_LOCK = Lock()


def contains_inference_var(t: Type) -> bool:
    """Reuse bounded scans of immutable types for solver-owned flexible variables.

    Alias arguments are scanned too.
    """
    if not t.aliases:
        if type(t) in _INFERENCE_VARIABLE_LEAVES:
            return isinstance(t, InferenceVarType)
        if isinstance(t, (RecordType, EnumType)) and not t.type_args:
            return False
    key = id(t)
    with _INFERENCE_VARIABLE_CACHE_LOCK:
        cached = _INFERENCE_VARIABLE_CACHE.get(key)
        if cached is not None:
            _INFERENCE_VARIABLE_CACHE.move_to_end(key)
            return cached[1]
        result = any(
            isinstance(node, InferenceVarType) for node in iter_distinct_types(t, alias_args=True)
        )
        # Retaining the handle prevents identity reuse while its result is cached.
        _INFERENCE_VARIABLE_CACHE[key] = (t, result)
        if len(_INFERENCE_VARIABLE_CACHE) > 8192:
            _INFERENCE_VARIABLE_CACHE.popitem(last=False)
        return result


# ---------------------------------------------------------------------------
# Built-in exception types
#
# These are pure handles — ``module_id=RESERVED_ID``, the host's own reserved
# identity sentinel — carrying no field data of their own; the shapes are the
# single source of truth defined once as ``TypeDef`` literals in
# ``semantics.type_table.BUILTIN_EXCEPTION_TYPE_DEFS`` (registered into every
# fresh ``TypeTable`` by ``create_seeded_type_table``). A source ``builtin
# exception`` of one of these names — in a standard-library module or in the
# program itself — gets its own distinct handle instead, carrying its own
# declaring module.
# ---------------------------------------------------------------------------


def _builtin_exception(name: str) -> ExceptionType:
    """Build the built-in exception handle for *name*, carrying its reserved identity.

    Each name is spelled once, here, and stamped with its own reserved
    identity, so a handle can never be paired with another name's identity.
    """
    return ExceptionType(name=name, module_id=RESERVED_ID, decl_id=_reserved_id(name))


# Abstract base: the hierarchy root, catchable but not constructible.
EXCEPTION_BASE = _builtin_exception("Exception")

BUILTIN_EXCEPTIONS: dict[str, ExceptionType] = {
    name: _builtin_exception(name)
    for name in (
        "Exception",
        "AgentCallError",
        "AgentParseError",
        "ExecError",
        # Raised for every runtime failure crossing an extern (Python FFI) call:
        # the Python callable raising, a return-contract violation (including a
        # seal violation), or an argument-conversion failure.
        "ExternError",
        "MaxIterationsExceeded",
        "MatchError",
        "IndexError",
        "KeyError",
        "DuplicateKeyError",
        "TypeError",
        "ArithmeticError",
        # Statically prevented by scope/typecheck (assignment to immutable bindings
        # and undeclared names), but still listed as catchable runtime
        # exceptions for any runtime paths that bypass the static passes.
        "UndefinedVariableError",
        "ImmutableBindingError",
        "Abort",
        # AgL: RecursionError raised when the call-depth limit is exceeded.
        "RecursionError",
        "CastError",
        # Raised by `std/value::parse`/`try-parse` on a malformed text argument.
        "ValueParseError",
        "JsonParseError",
        "RangeError",
        # Reference semantics makes cyclic arrays, dicts, and records constructible;
        # raised when rendering or JSON conversion re-enters a value already on its
        # path. Extern array/dict arguments cross as lazy views; repr of a view or
        # FFI view rendering that reaches a cycle raises this exception instead.
        "CyclicValueError",
        # Raised by the host for an effect blocked in a test.
        "BlockedEffectError",
    )
}

# Names of built-in exception types (cannot be redeclared as records/enums/aliases).
BUILTIN_EXCEPTION_NAMES: frozenset[str] = frozenset(BUILTIN_EXCEPTIONS)


# ---------------------------------------------------------------------------
# Built-in prelude types
#
# These are registered into every fresh TypeEnvironment alongside the built-in
# exceptions and are non-shadowable.  Their runtime semantics are implemented
# in the eval/runtime stages.
# ---------------------------------------------------------------------------

# ``ShellResult`` — the result of a ``shell`` call.
# These prelude constants are pure handles — their field/variant shapes are
# defined once as explicit ``TypeDef`` literals in
# ``semantics.type_table.BUILTIN_PRELUDE_TYPE_DEFS``.
_SHELL_RESULT_TYPE = RecordType(
    name="ShellResult", module_id=RESERVED_ID, decl_id=_reserved_id("ShellResult")
)

# ``Agent`` — a plain enum data value that specifies an agent backend.
_AGENT_TYPE = EnumType(name="Agent", module_id=RESERVED_ID, decl_id=_reserved_id("Agent"))


def standard_option_type(inner: Type) -> EnumType:
    """Return the standard library's ``Option[inner]`` under the host's reserved identity.

    The one constructor for a host-minted ``Option``, so every builtin
    signature and prelude field that names one agrees on its nominal
    identity rather than restating ``name``/``module_id``/``decl_id``.
    :func:`is_standard_option_enum` is the matching predicate.
    """
    return EnumType(
        name="Option",
        type_args=(inner,),
        module_id=RESERVED_ID,
        decl_id=_reserved_id("Option"),
    )


def standard_optional_type(inner: Type) -> EnumType:
    """Return the standard library's ``Optional[inner]`` under the host's reserved identity.

    The one constructor for a host-minted ``Optional``, mirroring
    :func:`standard_option_type`. :func:`is_standard_optional_enum` is the
    matching predicate.
    """
    return EnumType(
        name="Optional",
        type_args=(inner,),
        module_id=RESERVED_ID,
        decl_id=_reserved_id("Optional"),
    )


# The ``Option[text]`` type — the single source of truth shared with
# engine_keys and any other module that needs this type.
OPTION_TEXT_TYPE: EnumType = standard_option_type(TextType())


def _is_standard_enum(type_: Type, name: str) -> TypeGuard[EnumType]:
    """Return whether *type_* is the standard library's enum called *name*.

    Checked by nominal provenance, not by name alone: a user-declared
    ``enum Option[T]`` in the entry module shares the name but not the
    identity, and does not qualify. A standard enum either carries the
    host's reserved fallback identity (``RESERVED_ID``, as
    :data:`OPTION_TEXT_TYPE` does) or is declared under the standard
    library's module tree (e.g. ``std/option``).
    """
    return (
        isinstance(type_, EnumType)
        and type_.name == name
        and (type_.module_id.is_reserved or type_.module_id.is_standard_library)
    )


def is_standard_agent_enum(type_: Type) -> TypeGuard[EnumType]:
    """Return whether *type_* is the standard library's ``Agent`` enum."""
    return _is_standard_enum(type_, "Agent")


def is_standard_option_enum(type_: Type) -> TypeGuard[EnumType]:
    """Return whether *type_* is the standard library's ``Option`` enum.

    The single predicate shared by every layer that special-cases
    ``Option`` — typechecking's method-projection fallback,
    engine-setting decode, and the CLI's type-directed option projection.
    """
    return _is_standard_enum(type_, "Option")


def is_standard_optional_enum(type_: Type) -> TypeGuard[EnumType]:
    """Return whether *type_* is the standard library's ``Optional`` enum."""
    return _is_standard_enum(type_, "Optional")


def optional_value_type(type_: Type) -> Type | None:
    """Return ``T`` of a standard ``Option[T]`` or ``Optional[T]``, else ``None``."""
    if is_standard_option_enum(type_) or is_standard_optional_enum(type_):
        return type_.type_args[0]
    return None


def strip_option(type_: Type) -> Type:
    """Return the ``T`` of a standard ``Option[T]`` or ``Optional[T]``, else *type_* itself."""
    payload = optional_value_type(type_)
    return type_ if payload is None else payload


def _is_reached_through(type_: Type, alias: str) -> bool:
    """Return whether *type_*, optional or not, is reached through the builtin *alias*."""
    declaration = (alias, RESERVED_ALIAS_IDS[alias])
    return any(alias_declaration(ref) == declaration for ref in strip_option(type_).aliases)


def is_path_type(type_: Type) -> bool:
    """Return whether a host reads *type_* as a filesystem path.

    It does when the type, or the ``T`` of an optional one, is reached through the
    builtin ``path`` alias.
    """
    return _is_reached_through(type_, PATH_TYPE_NAME)


def is_duration_type(type_: Type) -> bool:
    """Return whether a host reads *type_* as a length of time.

    It does when the type, or the ``T`` of an optional one, is reached through the
    builtin ``duration`` alias.
    """
    return _is_reached_through(type_, DURATION_TYPE_NAME)


def is_negatable_host_type(type_: Type) -> bool:
    """Return whether a host spells *type_* with a negative polarity.

    ``bool`` and the standard optional enums: the one test shared by the
    CLI's ``--no-x`` projection and a program parameter's positional default,
    since a positional slot cannot spell the negative.
    """
    return (
        isinstance(type_, BoolType)
        or is_standard_option_enum(type_)
        or is_standard_optional_enum(type_)
    )


_OUTPUT_CONTRACT_TYPE = RecordType(
    name="OutputContract", module_id=RESERVED_ID, decl_id=_reserved_id("OutputContract")
)

_OUTPUT_CONTRACT_OPTION_TYPE = EnumType(
    name="OutputContractOption",
    module_id=RESERVED_ID,
    decl_id=_reserved_id("OutputContractOption"),
)

# ``AgentRequest`` — the request that the corresponding ``ask`` call would
# dispatch to its agent, surfaced as an AgL value by ``ask-request``.  This is
# the first-attempt request: ``attempt`` is always ``0`` and there is no
# retry context (no ``previous_invalid_output`` / ``validation_errors``),
# because ``ask-request`` never invokes the agent.
_AGENT_REQUEST_TYPE = RecordType(
    name="AgentRequest", module_id=RESERVED_ID, decl_id=_reserved_id("AgentRequest")
)

_SESSION_TRANSPORT_TYPE = EnumType(
    name="SessionTransport", module_id=RESERVED_ID, decl_id=_reserved_id("SessionTransport")
)

_SESSION_TYPE = RecordType(name="Session", module_id=RESERVED_ID, decl_id=_reserved_id("Session"))

_SESSION_STATS_TYPE = RecordType(
    name="SessionStats", module_id=RESERVED_ID, decl_id=_reserved_id("SessionStats")
)

_SESSION_ERROR_TYPE = ExceptionType(
    name="SessionError", module_id=RESERVED_ID, decl_id=_reserved_id("SessionError")
)

# ``Sandbox`` — the sandboxing options record; ``AgentSandbox`` widens it (enum-record
# unification: ``AgentSandbox::Sandbox`` IS a ``Sandbox`` value).
_SANDBOX_TYPE = RecordType(name="Sandbox", module_id=RESERVED_ID, decl_id=_reserved_id("Sandbox"))

_AGENT_SANDBOX_TYPE = EnumType(
    name="AgentSandbox", module_id=RESERVED_ID, decl_id=_reserved_id("AgentSandbox")
)

BUILTIN_PRELUDE_TYPES: dict[str, RecordType | EnumType | ExceptionType] = {
    "ShellResult": _SHELL_RESULT_TYPE,
    "Agent": _AGENT_TYPE,
    "OutputContract": _OUTPUT_CONTRACT_TYPE,
    "OutputContractOption": _OUTPUT_CONTRACT_OPTION_TYPE,
    "AgentRequest": _AGENT_REQUEST_TYPE,
    "SessionTransport": _SESSION_TRANSPORT_TYPE,
    "Session": _SESSION_TYPE,
    "SessionStats": _SESSION_STATS_TYPE,
    "SessionError": _SESSION_ERROR_TYPE,
    "Sandbox": _SANDBOX_TYPE,
    "AgentSandbox": _AGENT_SANDBOX_TYPE,
}

# Names of built-in prelude types (non-shadowable, like built-in exceptions).
BUILTIN_PRELUDE_TYPE_NAMES: frozenset[str] = frozenset(BUILTIN_PRELUDE_TYPES)

# The filesystem-location alias of ``text``, which hosts present as a path.
PATH_TYPE_NAME = "path"
# The length-of-time alias: ``decimal`` seconds.
DURATION_TYPE_NAME = "duration"

# Every ``builtin type`` alias the host knows, with the target it must declare.
# A name no declaration reaches still resolves to its target.
BUILTIN_ALIAS_TARGETS: Mapping[str, Type] = {
    PATH_TYPE_NAME: TextType(),
    DURATION_TYPE_NAME: DecimalType(),
}

#: Each builtin alias as a type, for where no declaration is loaded.
BUILTIN_ALIAS_TYPES: Mapping[str, Type] = {
    name: with_aliases(target, (AliasRef(name, RESERVED_ID, (), RESERVED_ALIAS_IDS[name]),))
    for name, target in BUILTIN_ALIAS_TARGETS.items()
}

#: Every built-in name a module's type namespace carries a reserved fallback
#: binding for, whether or not any source declares it.
BUILTIN_FALLBACK_TYPE_NAMES: frozenset[str] = frozenset(BUILTIN_EXCEPTIONS) | (
    BUILTIN_PRELUDE_TYPE_NAMES
)


def is_builtin_type_name(name: str) -> bool:
    """Whether bare *name* names a built-in type when no declaration is selected for it."""
    return name in BUILTIN_FALLBACK_TYPE_NAMES or name in BUILTIN_ALIAS_TARGETS


# Every bare name the host recognizes as a built-in exception, alias or prelude
# record/enum — used by ``spells_bare`` to recognize a standard-library
# declaration of one of them, as opposed to an ordinary, non-builtin
# declaration in the same module.
_BUILTIN_HOST_NAMES: frozenset[str] = (
    BUILTIN_EXCEPTION_NAMES | BUILTIN_PRELUDE_TYPE_NAMES | frozenset(BUILTIN_ALIAS_TARGETS)
)


def terminal_name(display_name: str) -> str:
    """Return the last segment of a ``::``-qualified nominal display name.

    Display names carry the module route and scope path a reader would write;
    a host that keys on the declaration alone wants only that final segment.
    """
    return display_name.rsplit("::", maxsplit=1)[-1]


def spell_nominal(
    module_id: ModuleId,
    scope_path: tuple[str, ...],
    name: str,
    decl_id: int,
    *,
    reader: Reader | None = None,
) -> str:
    """Spell the declaration of a nominal: the one spelling every diagnostic and display uses.

    Without a *reader* it is how a reader of no particular module writes it
    (:func:`spells_bare` decides the qualifier); with one, how that reader would.
    A superseded declaration carries its label while a labelling is installed
    (:func:`~agnette.agl.modules.ids.diagnostic_spelling`).
    """
    return spell_declaration(
        module_id,
        (*scope_path, name),
        reader=reader,
        decl_id=decl_id,
        bare=reader is None and spells_bare(module_id, name),
    )


def runtime_label(typ: Type) -> str:
    """Spell *typ* for a name a running program carries; never marks a superseded declaration."""
    with plain_spelling():
        return repr(typ)


#: How a diagnostic spells a part left out: an unsolved variable or a subterm past the budget.
ELIDED = "…"

#: Nodes a diagnostic spells before eliding the rest; no ordinary type reaches it.
SPELLING_BUDGET = 200


def spell_bounded(t: Type, budget: int = SPELLING_BUDGET) -> str:
    """Spell *t*, eliding subterms past the first *budget* nodes (depth-first) as :data:`ELIDED`.

    A type shared along a doubling chain spells exponentially large; this bounds the text.
    """
    left = budget

    def cut(node: Type) -> Type:
        nonlocal left
        if left <= 0:
            return TypeVarType(ELIDED)
        left -= 1
        if node.aliases:
            # Only the outermost alias is spelled, so only its arguments are cut.
            return with_aliases(node, (_map_ref(node.aliases[0], cut),))
        children = type_children(node)
        cut_children = tuple(cut(child) for child in children)
        if all(new is old for new, old in zip(cut_children, children, strict=True)):
            return node
        return replace_type_children(node, cut_children)

    return repr(cut(t))


def spells_bare(module_id: ModuleId, name: str) -> bool:
    """Return whether a nominal owned by *module_id* named *name* spells bare.

    True for a module with no path identity, whose declarations there is no
    qualifier to write; for the host's own reserved identities, which name no
    module a reader could write; and for a standard-library module's
    declaration of one of the built-in host names (exceptions and prelude types),
    so a built-in exception or prelude record/enum reads the same in diagnostics wherever
    it is declared.
    Any named module — including an ordinary, non-builtin standard-library
    declaration, and a named module the host happened to select as the entry —
    still qualifies, matching how a reader would write it.

    Shared by :func:`spell_nominal` and the type schema's nominal display, which spell a nominal
    the same way.
    """
    return (
        module_id.is_entry
        or module_id.is_reserved
        or (module_id.is_standard_library and name in _BUILTIN_HOST_NAMES)
    )


# Nominal prelude types available to internal APIs but excluded from source
# constructor scope. Source-level output contracts use the standard library.
COMPATIBILITY_PRELUDE_TYPE_NAMES: frozenset[str] = frozenset(
    {"OutputContract", "OutputContractOption"}
)


class CastKind(_enum.Enum):
    """Classification of a cast operation.

    Assigned by ``semantics.type_table.cast_classification``, which lives
    beside the declaration table because deciding a cast to ``json`` needs the
    table's non-data-reachability flags.
    """

    TOTAL_NOOP = "TOTAL_NOOP"  # source already assignable to target (no-op/widen)
    TOTAL_RENDER = "TOTAL_RENDER"  # render data value to text; a cyclic walk can fail
    TOTAL_JSON = "TOTAL_JSON"  # convert to json; a cyclic walk can fail
    IDENTITY_UPCAST = "IDENTITY_UPCAST"  # member record → containing enum; exception → ancestor
    NOMINAL_DOWNCAST = "NOMINAL_DOWNCAST"  # enum → member/overlapping enum; exception → descendant
    FALLIBLE = "FALLIBLE"  # runtime-fallible conversion
    GENERIC = "GENERIC"  # decided at run time, by the types the type variables stand for
    STATIC_ERROR = "STATIC_ERROR"  # statically impossible — raise AglTypeError


@dataclass(frozen=True, slots=True)
class CastSpec:
    """Resolved runtime cast descriptor stored in CheckedModule.cast_specs."""

    target_type: Type
    kind: CastKind
    #: Whether the cast reads its ``text`` source by ``Parse`` evidence.
    parses: bool = False
    #: Whether a generic cast needs source ``Show`` evidence.
    generic_show: bool = True
