"""Shared nominal type-declaration table for AgL.

``RecordType``/``EnumType``/``ExceptionType`` (see ``semantics.types``) are
lightweight handles — identified by the declaration they name (``decl_id``),
with ``(module_id, scope_path, name, type_args)`` for records/enums and
``(module_id, scope_path, name)`` for exceptions (never generic) as
resolution/display metadata — carrying no field/variant data of their own.
This module holds the single source of truth for their shapes: a table of
``TypeDef`` templates keyed by declaration identity (``DeclId``), populated by
the type builder as each declaration is resolved. A separate name index maps
each ``(module_id, scope_path, name)`` path (``DeclKey``) to the identity of
the newest declaration registered under it, so two declarations of the same
name path can coexist in the table — a name is a pointer to the newest
declaration bearing it, and an existing reference to a superseded declaration
keeps resolving to that declaration's own shape.

``TypeDef`` stores field/variant type *templates*: finite ``Type`` trees that
may reference the declaration's own type parameters via ``TypeVarType`` nodes
— the same kind of template already computed for generic types today
(``typecheck.env.GenericTypeDef.template``), just captured under one
representation shared by records, enums, and exceptions.
``TypeTable.record_fields``/``enum_members`` substitute a handle's
``type_args`` into those templates and memoize the result per handle;
``TypeTable.exception_fields`` has no ``type_args`` to substitute but instead
flattens the ``extends`` base chain into one field mapping. The table also
keeps plain ``MethodDef`` data keyed by nominal owner identity or by a built-in
receiver constructor. :meth:`TypeTable.method_candidates` returns every
declaration sharing an owner and name as one flat selection level: an
exception's own methods plus its ancestors', and a record's own methods plus
its counted owning enums' (:meth:`TypeTable.owning_enums_for_selection`).

``comparable_shape``/``satisfies`` live here rather than in ``semantics.types``
because their record/enum/exception arms consult the table's declaration-level
property flags instead of walking embedded fields; ``semantics.types`` cannot
import this module without a circular import. Those flags are one fixpoint per
:class:`~agnette.agl.semantics.type_table.DataProperty`
(``semantics.analyses.compute_declaration_flags``, cycle-safe by
construction), cached on :class:`TypeTable` and invalidated whenever the
table's declarations change. ``EQ`` backs ``=``/``!=``;
``JSON_CONVERTIBLE`` backs :meth:`TypeTable.nominal_is_json_convertible`;
``HASHABLE``/``DECODABLE`` back their traits; ``EXTERN_KEYABLE`` backs
:func:`is_extern_keyable`. :meth:`TypeTable.nominal_satisfies` takes the
structural ``BuiltinTrait`` (``Eq``/``Hashable``/``Decodable``) and maps it onto its
``DataProperty``; the JSON/extern properties have no builtin-trait spelling,
so their table methods use the fixpoint directly.

:func:`satisfies` checks a structural constraint (``Eq``/``Hashable``/``Decodable``, see
``agnette.agl.builtin_traits``) with a type-variable oracle answering for every
type-variable leaf, or in open-world mode (no oracle) where a type variable, the
bottom type, and an unresolved inference variable all count as satisfied. Its
nominal case consults the same declaration-flags fixpoint via
:meth:`TypeTable.nominal_satisfies`. The checker reaches it only through
``semantics.traits`` goals. :func:`is_json_convertible`/:func:`is_extern_keyable` are
separate structural walks with no oracle — a bare type
variable is never convertible; the extern key rule instead assumes every
type variable in a key ``Hashable``.

:meth:`TypeTable.has_finite_schema` answers a related but distinct
whole-type question: not "does this type
support ``=``?" but "is this type's reachable *instantiation closure* finite
(so it has a finite JSON schema)?" — a generic recursive declaration may
reference itself at ever-larger arguments (polymorphic recursion), which
never blocks construction/matching/equality but does mean no finite schema
exists. Backed by ``semantics.analyses.compute_finite_closure``, cached and
invalidated the same way as the declaration-flags fixpoints above.
:meth:`TypeTable.first_infinite_declaration`/:meth:`TypeTable.no_finite_schema_reason`
build on the same query to name the culprit declaration for a use-site
diagnostic (agent output target, decoding target, parameter type).
"""

from __future__ import annotations

import enum
import string
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from itertools import chain
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, assert_never, cast

from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.ir.cast_plans import CastAction, cast_plan
from agnette.agl.ir.contracts import DecodeSource
from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.reserved_nominals import (
    AGENT_SANDBOX_ALIASES,
    NO_DECL_ID,
    RESERVED_TRAIT_IDS,
    require_reserved_enum_member_id,
)
from agnette.agl.ir.reserved_nominals import require_reserved_nominal_id as _reserved_id
from agnette.agl.modules.ids import RESERVED_ID, ModuleId, NominalLabels
from agnette.agl.self_validation import self_validation_enabled
from agnette.agl.semantics.external_names import NO_EXTERNAL_NAME, ExternalName
from agnette.agl.semantics.types import (
    BUILTIN_ALIAS_TYPES,
    BUILTIN_PRELUDE_TYPES,
    EXCEPTION_BASE,
    PATH_TYPE_NAME,
    AliasRef,
    ArrayType,
    BoolType,
    BottomType,
    CastKind,
    CheckedType,
    DecimalType,
    DictType,
    EnumType,
    ExceptionType,
    FunctionType,
    InferenceVarType,
    InternedTypeId,
    IntType,
    JsonType,
    RecordType,
    TextType,
    TraitType,
    Type,
    TypePool,
    TypeTemplate,
    TypeTemplateMatch,
    TypeVarType,
    UnitType,
    contains_inference_var,
    contains_type_var,
    convertible,
    free_type_vars,
    is_assignable,
    is_scalar_json_shaped,
    iter_displayed_types,
    iter_distinct_types,
    match_nominal_owner_template,
    spell_bounded,
    spell_nominal,
    spelled_declaration,
    standard_option_type,
    standard_optional_type,
    substitute,
    transform_type,
    type_children,
    types_can_unify,
    with_aliases,
)
from agnette.agl.semantics.values import BoolValue, RecordValue, TextValue, Value
from agnette.agl.zones import ParamZone
from agnette.util.graph import bfs_first

if TYPE_CHECKING:
    from agnette.agl.semantics.analyses import DeclarationFlags, FiniteClosure, Growth
    from agnette.agl.semantics.parse_plans import ParseStructure
    from agnette.agl.semantics.shapes import ShapeBuilder

TypeDefKind = Literal["record", "enum", "exception"]
#: A declaration's name path — ``(module_id, scope_path, name)``. Used only
#: for name resolution (the ``TypeTable`` name index, ``get``); it is not a
#: declaration's identity (see :data:`DeclId`), since more than one
#: declaration may share a name path over a table's lifetime.
DeclKey = tuple[ModuleId, tuple[str, ...], str]
#: A declaration's identity: an AST node id, a reserved id (see
#: ``ir.reserved_nominals``), or ``NO_DECL_ID`` when none is attached. This is
#: the ``TypeTable``'s real key — see the module docstring.
DeclId = int
NominalOwner = RecordType | EnumType | ExceptionType


@dataclass(frozen=True, slots=True, order=True)
class SuperStep:
    """One projection from the trait declaration *trait* to its supertrait number *position*."""

    trait: DeclId
    position: int


@dataclass(frozen=True, slots=True)
class MethodDef:
    """Plain declaration data for one nominal, built-in or trait-receiver method.

    ``module_id``/``scope_path``/``name`` and ``decl_node_id`` identify the
    declared function, not its owner: a root ``Point`` method ``Point::move``
    has declaration scope ``("Point",)``, while the table files it under the
    ``Point`` DECLARATION's own identity (see :meth:`TypeTable.register_method`).
    ``signature`` is the method's ordinary function type, including its
    receiver as the first parameter. ``receiver_type_param_arity`` records how
    many leading method type parameters belong to the receiver type. Its
    constraint block lives on the method's own ``FunctionSignature``
    (``TypeEnvironment.get_function_signature_by_node_id(decl_node_id)``), not
    here. ``trait_owner`` is the trait a derived method or self-member extends, whose
    receiver is the trait's first parameter and binds only it (``receiver_type_param_arity``
    is 1); it is ``None`` for nominal and built-in receiver methods.

    A trait member selected on a trait value (``is_trait_member``) is a synthetic
    ``MethodDef`` over the member's declared header: its ``signature`` leads with the trait
    value as receiver, which stands for the member scheme's first constraint (the trait
    itself) rather than a declared parameter. When a supertrait declares the member,
    ``supertrait_application`` is that supertrait over the selected trait's own parameters
    and ``supertrait_path`` projects a value of the selected trait to a value of it.
    """

    module_id: ModuleId
    scope_path: tuple[str, ...]
    name: str
    decl_node_id: int
    signature: FunctionType
    receiver_type_param_arity: int
    type_params: tuple[str, ...] = ()
    is_builtin: bool = False
    is_trait_member: bool = False
    supertrait_application: TraitType | None = None
    supertrait_path: tuple[SuperStep, ...] = ()
    trait_owner: DeclId | None = None

    @property
    def declaration_key(self) -> DeclKey:
        return self.module_id, self.scope_path, self.name


@dataclass(frozen=True, slots=True)
class TraitMember:
    """One trait member: its name, whether it carries a default body, and whether it has ``self``.

    The member's scheme ``[P…, own…]{Trait[P…], own…}(params) -> result`` is its ordinary
    function signature: the trait's type parameters then the member's own, the trait
    applied to its parameters leading the constraints, with parameter names, zones and
    default presence. It is reached through ``TypeEnvironment.member_signature``.
    """

    name: str
    decl_node_id: DeclId
    has_default_body: bool
    has_self: bool = False


@dataclass(frozen=True, slots=True)
class ConstraintSpec:
    """One entry of a constraint block: a trait application, optionally named."""

    trait: TraitType
    name: str | None = None

    def substituted(self, substitution: Mapping[str, Type]) -> ConstraintSpec:
        """This entry with *substitution* applied to its trait's arguments."""
        return ConstraintSpec(substitute(self.trait, substitution), self.name)


@dataclass(frozen=True, slots=True)
class TraitDef:
    """Plain declaration data for one trait.

    ``supertraits`` are :class:`TraitType` templates over ``type_params``: the
    declaration's ``extends`` entries, resolved in the builder's second phase
    (the shell registered in the first carries none). ``members`` are the
    trait's own members, resolved by the function-signature pre-pass.
    ``builtin`` is set on the seeded def of each :class:`BuiltinTrait`; a
    ``builtin trait`` declaration binds to it (:class:`TraitBinding`).
    """

    name: str
    module_id: ModuleId
    scope_path: tuple[str, ...]
    decl_node_id: DeclId
    type_params: tuple[str, ...]
    supertraits: tuple[TraitType, ...] = ()
    members: tuple[TraitMember, ...] = ()
    builtin: BuiltinTrait | None = None

    @property
    def declaration_key(self) -> DeclKey:
        return self.module_id, self.scope_path, self.name

    def self_members(self, name: str | None = None) -> tuple[TraitMember, ...]:
        """Return the members with ``self``, only those called *name* when given."""
        return tuple(
            member
            for member in self.members
            if member.has_self and (name is None or member.name == name)
        )

    def generic_handle(self) -> TraitType:
        """Return this trait applied to its own type parameters."""
        return self.handle(tuple(TypeVarType(param) for param in self.type_params))

    def handle(self, type_args: tuple[Type, ...] = ()) -> TraitType:
        """Return this trait applied to *type_args*."""
        return TraitType(
            name=self.name,
            type_args=type_args,
            module_id=self.module_id,
            scope_path=self.scope_path,
            decl_id=self.decl_node_id,
        )


@dataclass(frozen=True, slots=True)
class TraitBinding:
    """A ``builtin trait`` declaration (*decl_id*, at name path *key*) bound to its seeded def.

    ``members`` are the declaration's members, which the seeded def takes.
    """

    decl_id: DeclId
    key: DeclKey
    kind: BuiltinTrait
    members: tuple[TraitMember, ...] = ()


@dataclass(frozen=True, slots=True)
class InstanceDef:
    """Plain declaration data for one instance of a user trait.

    ``head`` is the trait application the instance provides over ``type_params`` and
    ``context`` the constraints it requires of them. An unnamed instance (``is_named``
    false) is declared under its spelling as ``name``. ``decl_node_id`` is the identity
    of the declaration whose value (a named instance's binding, or the evidence an
    unnamed one provides) the instance denotes. ``display_name`` is what diagnostics call it
    (``name`` is its key). ``is_block`` tells a block instance (a record of member closures)
    from an ``instance def`` (an arbitrary constant expression).
    """

    name: str
    module_id: ModuleId
    scope_path: tuple[str, ...]
    decl_node_id: DeclId
    type_params: tuple[str, ...]
    context: tuple[ConstraintSpec, ...]
    head: TraitType
    is_named: bool
    display_name: str
    is_block: bool

    @property
    def declaration_key(self) -> tuple[ModuleId, tuple[str, ...], str]:
        """The module, scope path and name a redeclaration of this instance shares."""
        return (self.module_id, self.scope_path, self.name)


def method_receiver_applies(method: MethodDef, owner: Type) -> bool:
    """Test whether a built-in method's receiver template can match *owner*.

    Only receiver-prefix parameters and unsolved inference variables are flexible.
    Selection does not bind them; specialization does so in the checker.
    """
    receiver_type_params = method.type_params[: method.receiver_type_param_arity]
    return types_can_unify(method.signature.params[0], owner, left_params=receiver_type_params)


class DataProperty(enum.Enum):
    """One declaration-level structural property computed by the shared fixpoint.

    ``EQ``/``HASHABLE``/``DECODABLE`` back the builtin ``Eq``/``Hashable``/
    ``Decodable`` traits (``agnette.agl.builtin_traits.BuiltinTrait``); ``JSON_CONVERTIBLE``
    backs ``as json``/``as text`` and every wire boundary; ``EXTERN_KEYABLE``
    backs extern signatures. Each has its own :class:`LeafPolicy` in
    :data:`LEAF_POLICIES`. The shared fixpoint itself
    (:func:`~agnette.agl.semantics.analyses.compute_declaration_flags`) lives in
    ``semantics.analyses``, which imports this enum and :data:`LEAF_POLICIES`
    from here.
    """

    EQ = "eq"
    HASHABLE = "hashable"
    DECODABLE = "decodable"
    JSON_CONVERTIBLE = "json_convertible"
    EXTERN_KEYABLE = "extern_keyable"


@dataclass(frozen=True, slots=True)
class LeafPolicy:
    """What counts as "bad" evidence for one declaration-level fixpoint.

    ``recurse_containers`` — ``True`` to recurse into an ``array``/``dict``'s
    element/value type; ``False`` to flag the container outright.
    ``var_fields_bad`` — whether a declaration's own ``var`` field (or, for
    an enum, one of its members' own) is itself bad.
    ``non_data_bad`` — whether a function or ``unit`` leaf is bad outright;
    when ``False``, a function leaf is instead evaluated by recursing into
    its parameter and result types (``unit`` is then never bad).
    ``dict_key_ok`` — ``None`` when a ``dict``'s key type is never itself bad
    (its own recursion covers key and value alike); otherwise a per-policy
    key-form check over a key position (a direct ``dict`` key, or a type
    argument filling another declaration's own key parameter): the key is bad
    outright unless the check accepts it (still subject to
    ``recurse_containers`` for the value type either way). Its third
    argument is the set of the enclosing declaration's own type parameters
    to assume satisfy the rule — deferred, like any bare type variable, to
    whatever concrete argument a later reference supplies for them; empty at
    a closed, concrete reference site.
    ``exceptions_bad`` — whether every exception type is itself bad.

    The remaining fields drive the culprit search (:meth:`TypeTable.representation_culprit`),
    set only for the properties it serves. ``decide`` — whether a type has the property,
    under builtin givens. ``var_trait`` — the builtin trait the oracle judges a
    type variable by; ``None`` when a type variable never has the property, in which case
    every one is also deferred, at a dict key, to the leaf search. ``names_open_leaves`` —
    whether a trait, bottom or inference-variable leaf is named as a culprit (``False``: not
    named).
    """

    recurse_containers: bool
    var_fields_bad: bool
    non_data_bad: bool
    dict_key_ok: Callable[[Type, "TypeTable", frozenset[str]], bool] | None
    exceptions_bad: bool = False
    decide: Callable[[Type, "TypeTable", "BuiltinGiven"], bool] | None = None
    var_trait: BuiltinTrait | None = None
    names_open_leaves: bool = False


def _json_convertible(t: Type, table: "TypeTable", _oracle: "BuiltinGiven") -> bool:
    return is_json_convertible(t, table)


def _deciding(kind: BuiltinTrait) -> Callable[[Type, "TypeTable", "BuiltinGiven"], bool]:
    """The culprit search's decision for ``Eq`` or ``Hashable``: :func:`satisfies` *kind*."""
    return lambda t, table, oracle: satisfies(t, kind, table, oracle)


def _decodable(t: Type, table: "TypeTable", oracle: "BuiltinGiven") -> bool:
    """``Decodable`` of *t*, which also demands every type variable it mentions be."""
    return satisfies(t, BuiltinTrait.DECODABLE, table, oracle) and all(
        oracle(TypeVarType(name), BuiltinTrait.DECODABLE) for name in free_type_vars(t)
    )


def dict_key_is_hashable(
    key: Type, table: "TypeTable", assume_ok: frozenset[str] = frozenset()
) -> bool:
    """``JSON_CONVERTIBLE``'s and ``DECODABLE``'s dict-key rule: the key must be ``Hashable``.

    *assume_ok* — see :attr:`LeafPolicy.dict_key_ok`.
    """
    return satisfies(
        key,
        BuiltinTrait.HASHABLE,
        table,
        lambda typ, _kind: isinstance(typ, TypeVarType) and typ.name in assume_ok,
    )


def dict_key_is_hashable_assuming_type_vars(
    key: Type, table: "TypeTable", assume_ok: frozenset[str] = frozenset()
) -> bool:
    """``EXTERN_KEYABLE``'s dict-key rule: ``Hashable``, assuming every free type variable is.

    Extern code builds keys of a type variable's instantiation, so a type
    variable (bounded or not) passes wherever it occurs in the key.
    *assume_ok* — see :attr:`LeafPolicy.dict_key_ok`.
    """
    return dict_key_is_hashable(key, table, assume_ok | free_type_vars(key))


#: Property -> the policy computing its declaration-level "does not satisfy"
#: set (see ``semantics.analyses.compute_declaration_flags``): EQ flags a
#: declaration that unconditionally reaches ``unit``/a function type,
#: recursing into ``array``/``dict``; HASHABLE flags one that is not deeply
#: immutable data — a function/unit/``var`` field, or an ``array``/``dict``
#: outright (never recursed into); JSON_CONVERTIBLE additionally flags a dict
#: keyed by a non-``Hashable`` type; DECODABLE is JSON_CONVERTIBLE that also
#: flags every exception; EXTERN_KEYABLE instead requires a key
#: that is ``Hashable`` assuming its type variables are and, unlike
#: JSON_CONVERTIBLE, a function leaf is not bad (a callback's parameters are
#: built by the companion), so it recurses into function types instead of
#: flagging them.
LEAF_POLICIES: Mapping[DataProperty, LeafPolicy] = MappingProxyType(
    {
        DataProperty.EQ: LeafPolicy(
            recurse_containers=True,
            var_fields_bad=False,
            non_data_bad=True,
            dict_key_ok=None,
            decide=_deciding(BuiltinTrait.EQ),
            var_trait=BuiltinTrait.EQ,
            names_open_leaves=True,
        ),
        DataProperty.HASHABLE: LeafPolicy(
            recurse_containers=False,
            var_fields_bad=True,
            non_data_bad=True,
            dict_key_ok=None,
            decide=_deciding(BuiltinTrait.HASHABLE),
            var_trait=BuiltinTrait.HASHABLE,
            names_open_leaves=True,
        ),
        DataProperty.DECODABLE: LeafPolicy(
            recurse_containers=True,
            var_fields_bad=False,
            non_data_bad=True,
            dict_key_ok=dict_key_is_hashable,
            exceptions_bad=True,
            decide=_decodable,
            var_trait=BuiltinTrait.DECODABLE,
            names_open_leaves=True,
        ),
        DataProperty.JSON_CONVERTIBLE: LeafPolicy(
            recurse_containers=True,
            var_fields_bad=False,
            non_data_bad=True,
            dict_key_ok=dict_key_is_hashable,
            decide=_json_convertible,
        ),
        DataProperty.EXTERN_KEYABLE: LeafPolicy(
            recurse_containers=True,
            var_fields_bad=False,
            non_data_bad=False,
            dict_key_ok=dict_key_is_hashable_assuming_type_vars,
        ),
    }
)


_KIND_PROPERTIES: Mapping[BuiltinTrait, DataProperty] = MappingProxyType(
    {
        BuiltinTrait.EQ: DataProperty.EQ,
        BuiltinTrait.HASHABLE: DataProperty.HASHABLE,
        BuiltinTrait.DECODABLE: DataProperty.DECODABLE,
    }
)


def _trait_data_property(kind: BuiltinTrait) -> DataProperty:
    """Map a builtin trait onto its declaration-flags property.

    The single place ``BuiltinTrait`` is translated to a :class:`DataProperty`;
    ``JSON_CONVERTIBLE`` and ``EXTERN_KEYABLE`` have no builtin-trait spelling.
    """
    return _KIND_PROPERTIES[kind]


@dataclass(frozen=True, slots=True)
class TypeDef:
    """One nominal type declaration's parameter list and shape templates.

    ``fields``/``members`` are stored as tuples so ``TypeDef`` stays hashable
    and declaration order is explicit. ``members`` contains record handles;
    the record declarations own their fields. ``TypeTable`` substitutes a
    handle's ``type_args`` into these templates and caches the result.

    ``fields``  — field templates for records; for exceptions, the
                  exception's OWN field templates only — NOT flattened with
                  the base chain (see :meth:`TypeTable.exception_fields`).
    ``members`` — record type templates for enums (empty for
                  records/exceptions).
    ``mutable_fields`` — names of the ``var`` fields a record declares (a
                  subset of ``fields``); always empty for enums and
                  exceptions, neither of which admits a mutable field.
    ``abstract`` — exception metadata: ``True`` for the hierarchy root
                   (catchable but not constructible); unused for
                   records/enums.
    ``base``     — exception metadata: the resolved declaration identity
                   (``DeclId``) of the ``extends`` target, or ``None`` for the
                   root; unused for records/enums.
    ``field_kinds`` — each field's own ``ParamZone``, in ``fields`` order;
                   for an exception, its OWN kinds only (see
                   :meth:`TypeTable.field_kinds` for the flattened base
                   chain).
    ``field_has_default`` — whether each field has a declared default,
                   strictly paired with ``fields`` like ``field_kinds``.
                   Construction may leave it ``None``, which
                   ``__post_init__`` normalizes to an all-``False`` tuple the
                   length of ``fields`` — the common case for a declaration
                   with no defaulted fields, sparing every such call site an
                   explicit all-``False`` literal; a *typedef* is therefore
                   never actually seen holding ``None`` once built. The
                   default EXPRESSION itself is never stored here — presence
                   is a fact about the type's shape, but the expression is
                   ordinary code, so it reaches later passes the same route a
                   function parameter default does: lowered with the
                   declaration into the constructor descriptor's own
                   ``IrFunctionParam.default``-shaped slot, independent of
                   ``syntax``/``ir``. For an exception, its OWN presence
                   flags only (see :meth:`TypeTable.field_has_default` for
                   the flattened base chain, which inherits a base field's
                   default unchanged).
    ``is_builtin`` — ``True`` when this entry came from a source ``builtin``
                   declaration, at whatever path it was written. It is
                   metadata about the declaration, not part of its shape, so
                   it is excluded from equality/hashing (``compare=False``):
                   :meth:`_TypeBuilder._validate_builtin_shape` compares a
                   ``builtin`` declaration's whole ``TypeDef`` against a
                   seeded canonical literal, which never sets this flag.
    ``decl_node_id`` — the identity of the declaration this ``TypeDef``
                   describes (an AST node id, or a reserved id for a
                   host-known built-in name — see ``ir.reserved_nominals``),
                   or ``NO_DECL_ID`` when none is attached. Like
                   ``is_builtin``, it is metadata about the declaration
                   rather than part of its shape, so it too is excluded from
                   equality/hashing (``compare=False``) for the same reason:
                   :meth:`_TypeBuilder._validate_builtin_shape`'s comparison
                   against a seeded canonical literal must not fail merely
                   because the two carry different declaration identities.
    ``is_inline_enum_member`` — ``True`` for a synthetic record declaration
                   created by an inline enum member, as opposed to a
                   separately declared record an enum references.
    ``external_name`` — a record's own ``@name``/``@json-name`` spellings
                   (its value-syntax name and its JSON tag as an enum
                   member); unused for enums and exceptions.
    ``field_external_names`` — ``(field_name, ExternalName)`` pairs for the
                   OWN fields carrying ``@name``/``@json-name``, in
                   declaration order; unrenamed fields are absent.
    ``opaque``     — ``True`` for a record declared ``@opaque``: its values are
                   minted by a companion or the host, never built or updated in
                   source, and are non-data in every analysis. Unused for enums
                   and exceptions.
    ``doc``        — the declaration's recognized ``@doc`` prose, when present.
                   It is presentation metadata rather than part of the type's
                   semantic shape, so it is excluded from equality/hashing.
    ``field_docs`` — ``(field_name, doc)`` pairs for the OWN fields carrying
                   ``@doc``, in declaration order; excluded from
                   equality/hashing like ``doc``.
    """

    kind: TypeDefKind
    name: str
    module_id: ModuleId
    scope_path: tuple[str, ...] = ()
    type_params: tuple[str, ...] = ()
    fields: tuple[tuple[str, Type], ...] = ()
    mutable_fields: frozenset[str] = frozenset()
    members: tuple[RecordType, ...] = ()
    abstract: bool = False
    base: DeclId | None = None
    field_kinds: tuple[ParamZone, ...] = ()
    field_has_default: tuple[bool, ...] | None = None
    is_builtin: bool = field(default=False, compare=False)
    decl_node_id: int = field(default=NO_DECL_ID, compare=False)
    is_inline_enum_member: bool = field(default=False, compare=False)
    external_name: ExternalName = NO_EXTERNAL_NAME
    field_external_names: tuple[tuple[str, ExternalName], ...] = ()
    opaque: bool = False
    doc: str | None = field(default=None, compare=False)
    field_docs: tuple[tuple[str, str], ...] = field(default=(), compare=False)

    def __post_init__(self) -> None:
        """Normalize an omitted ``field_has_default`` into all-``False``.

        Every construction site that declares no defaulted field may simply
        leave ``field_has_default`` unset; this fills the length ``fields``
        requires so a *typedef* is never actually seen holding ``None``.
        Normalizing here (not lazily in an accessor) is also what keeps
        equality meaningful: a seeded canonical literal that omits the
        argument and a source declaration whose builder computed an explicit
        all-``False`` tuple end up holding the identical value.
        """
        if self.field_has_default is None:
            object.__setattr__(self, "field_has_default", (False,) * len(self.fields))

    def handle(self, type_args: tuple[Type, ...] = ()) -> RecordType | EnumType | ExceptionType:
        """Return the ``RecordType``/``EnumType``/``ExceptionType`` handle naming this ``TypeDef``.

        Convenience for call sites that hold a ``TypeDef`` and need the
        corresponding handle (e.g. to register a value, or to pass to
        :meth:`TypeTable.record_fields`/:meth:`TypeTable.enum_members`/
        :meth:`TypeTable.exception_fields`). *type_args* defaults to ``()``
        for non-generic defs and is empty for an exception (exceptions are
        never generic). The returned handle's ``decl_id`` is stamped from
        ``self.decl_node_id``.
        """
        match self.kind:
            case "record":
                return self.record_handle(type_args)
            case "enum":
                return self.enum_handle(type_args)
            case "exception":
                return self.exception_handle()
            case _ as unreachable:  # pragma: no cover
                assert_never(unreachable)

    def generic_handle(self) -> RecordType | EnumType | ExceptionType:
        """Return the handle naming this declaration applied to its own type parameters."""
        return self.handle(tuple(TypeVarType(param) for param in self.type_params))

    @property
    def declaration_key(self) -> DeclKey:
        """The name path this declaration claims."""
        return self.module_id, self.scope_path, self.name

    def record_handle(self, type_args: tuple[Type, ...] = ()) -> RecordType:
        """Return the ``RecordType`` handle naming this record ``TypeDef``."""
        return RecordType(
            name=self.name,
            type_args=type_args,
            module_id=self.module_id,
            scope_path=self.scope_path,
            decl_id=self.decl_node_id,
        )

    def enum_handle(self, type_args: tuple[Type, ...] = ()) -> EnumType:
        """Return the ``EnumType`` handle naming this enum ``TypeDef``."""
        return EnumType(
            name=self.name,
            type_args=type_args,
            module_id=self.module_id,
            scope_path=self.scope_path,
            decl_id=self.decl_node_id,
        )

    def exception_handle(self) -> ExceptionType:
        """Return the ``ExceptionType`` handle naming this exception ``TypeDef``."""
        return ExceptionType(
            name=self.name,
            module_id=self.module_id,
            scope_path=self.scope_path,
            decl_id=self.decl_node_id,
        )


#: Whether a builtin goal has an exact given. ``None`` in its place means open-world mode,
#: where type variables, bottom and inference variables count as satisfied.
BuiltinGiven = Callable[[Type, BuiltinTrait], bool]


def no_builtin_given(typ: Type, kind: BuiltinTrait) -> bool:
    """The oracle of a closed world with no givens."""
    return False


#: The declaration fields that reach a culprit as ``(field name, owner type)``, innermost first,
#: each owner as instantiated by the references leading to it.
Through = tuple[tuple[str, Type], ...]


@dataclass(frozen=True, slots=True)
class NonDataLeaf:
    """A bad leaf (``unit``, a function, an unsatisfied type variable, ...) in a type's own
    structure."""

    leaf: Type


@dataclass(frozen=True, slots=True)
class NonDataField:
    """A declaration field whose type reaches the bad *leaf*.

    *field_type* is the declared type, unless the leaf only arrives through a type argument.
    """

    typedef: TypeDef
    field_name: str
    field_type: Type
    leaf: Type
    through: Through


@dataclass(frozen=True, slots=True)
class BadDictKey:
    """A non-``Hashable`` dict key type reached directly in a type's own structure."""

    key_type: Type


@dataclass(frozen=True, slots=True)
class BadDictKeyField:
    """A declaration field whose own dict key type is not ``Hashable``."""

    typedef: TypeDef
    field_name: str
    key_type: Type
    through: Through


@dataclass(frozen=True, slots=True)
class BadKeyArgument:
    """A reference supplies *argument* for *target*'s own dict-key parameter *param_name*, and
    *argument* is not ``Hashable``; *through* reaches the dict key it ends up as.

    *source*/*field_name* name the field of *source* whose type carries the
    offending reference, or are both ``None`` when the reference is the
    examined type's own, or an argument of it.
    """

    source: TypeDef | None
    field_name: str | None
    target: TypeDef
    param_name: str
    argument: Type
    through: Through


#: Why a type lacks a representation, as one tagged structural culprit — see
#: :meth:`TypeTable.representation_culprit`.
JsonRepresentationCulprit = (
    NonDataLeaf | NonDataField | BadDictKey | BadDictKeyField | BadKeyArgument
)


@dataclass(frozen=True, slots=True)
class MutableField:
    """A ``var`` field, which keeps its owner from being ``Hashable``.

    *typedef* declares it (an enum's member record, for an enum); *through* reaches its owner.
    """

    typedef: TypeDef
    field_name: str
    through: Through


#: Why a type lacks a builtin trait — see :meth:`TypeTable.trait_culprit`.
TraitCulprit = JsonRepresentationCulprit | MutableField


@dataclass(frozen=True, slots=True)
class ExceptionNesting:
    """Pre-order numbering of the live exception hierarchy, for O(1) ancestry tests.

    ``pre`` numbers each exception depth-first in registration order. The
    exceptions descending from one are exactly those numbered strictly between
    its ``pre`` and its ``end``; ``depth`` is the length of its base chain.
    Orphaned exceptions are absent (see :meth:`TypeTable.orphan`).
    """

    pre: Mapping[DeclId, int]
    end: Mapping[DeclId, int]
    depth: Mapping[DeclId, int]


@dataclass(frozen=True, slots=True)
class AliasDef:
    """A type alias declaration.

    ``body`` is its resolved target over ``type_params``, ``None`` until that is resolved.
    """

    name: str
    module_id: ModuleId
    scope_path: tuple[str, ...]
    decl_node_id: DeclId
    type_params: tuple[str, ...] = ()
    body: Type | None = None

    @property
    def declaration_key(self) -> DeclKey:
        return (self.module_id, self.scope_path, self.name)


# Aliases no source can write, marking the parts of types canonicalized as unboundedly many.
_GROWN_ALIAS = AliasRef("_", RESERVED_ID, (), NO_DECL_ID)
#: Marks a type whose aliases with arguments were dropped; it is not spelled.
_DROPPED_ALIAS = AliasRef("", RESERVED_ID, (), NO_DECL_ID)
_MARKERS = (_GROWN_ALIAS, _DROPPED_ALIAS)

#: Stands for a type argument nothing depends on, taking unboundedly many types: ``unit``,
#: told apart from it by its alias.
GROWN: Type = with_aliases(UnitType(), (_GROWN_ALIAS,))


class DependsOnGrown(Exception):
    """Whether *instance* applies depends on what making a growing type's arguments canonical
    would erase.
    """

    def __init__(self, instance: InstanceDef) -> None:
        super().__init__(instance)
        self.instance = instance


def mentions_grown(typ: Type) -> bool:
    """Whether *typ* holds a part canonicalized as taking unboundedly many types."""
    pending = [typ]
    while pending:
        node = pending.pop()
        if any(ref in _MARKERS for ref in node.aliases):
            return True
        pending.extend(type_children(node))
    return False


def _head_constructor(typ: Type) -> object:
    """What instances are found by: the constructor of *typ*, one for all type variables."""
    if isinstance(typ, (RecordType, EnumType, ExceptionType)):
        return type(typ), typ.decl_id
    return type(typ)


class TypeTable:
    """Mutable registry of ``TypeDef``s keyed by declaration identity (``DeclId``).

    Populated by the type builder as each declaration's body is resolved; a
    single instance is shared across a module graph's per-module environments
    so every module's declarations land in the same table. A name index maps
    each ``(module_id, scope_path, name)`` path to the identity of the newest
    declaration registered under it (see :meth:`register`), so a name lookup
    (:meth:`get`) always answers with the newest declaration while an older
    declaration remains retrievable by identity (:meth:`get_by_id`) — a
    superseded declaration is retained, never removed.
    """

    def __init__(self) -> None:
        self._defs: dict[DeclId, TypeDef] = {}
        # Name path -> the identity of the newest declaration registered
        # under it. A name lookup (get) always resolves through this index.
        self._name_index: dict[DeclKey, DeclId] = {}
        # Identities of declarations that never took effect (see :meth:`orphan`).
        # Retained in ``_defs`` so their linked descriptors stay derivable, but
        # excluded from every query about what the session actually declares.
        self._orphaned: set[DeclId] = set()
        # Traits are plain declaration data apart from the type namespace: keyed
        # by identity, with a name index to the newest declaration of a name
        # path like ``_name_index``.
        self._traits: dict[DeclId, TraitDef] = {}
        self._trait_name_index: dict[DeclKey, DeclId] = {}
        # Aliases, apart from the types: keyed by identity, with a name index to the newest
        # declaration of a name path like ``_name_index``.
        self._aliases: dict[DeclId, AliasDef] = {}
        self._alias_name_index: dict[DeclKey, DeclId] = {}
        # Method name -> traits with a self-member or a derived method of that name, current or
        # superseded (reads filter by ownership): selection reads it instead of scanning traits.
        # Derived-method names are pruned on method rewind, so a read names only traits that
        # still have the method; superseded or rewound traits stay and are filtered at read time.
        self._trait_methods_by_name: dict[str, set[DeclId]] = {}
        # Name path -> the identities of every declaration registered under it, oldest first (types
        # and aliases together, traits apart): a superseded one's position numbers its label.
        self._type_generations: dict[DeclKey, list[DeclId]] = {}
        self._trait_generations: dict[DeclKey, list[DeclId]] = {}
        # Node id of a ``builtin trait`` declaration -> its name path and the host trait whose
        # seeded def it is (:meth:`bind_builtin_trait`).
        self._trait_bindings: dict[DeclId, TraitBinding] = {}
        # The binding whose members each seeded def currently has, by its reserved id.
        self._builtin_declarations: dict[DeclId, TraitBinding] = {}
        # Instances by the identity of the trait they provide, then by their own.
        self._instances: dict[DeclId, dict[DeclId, InstanceDef]] = {}
        self._instances_by_decl: dict[DeclId, InstanceDef] = {}
        self._replaced_instances: dict[DeclId, DeclId] = {}
        # Parse structures built without givens, by exact type (:meth:`cached_parse_structure`).
        self._parse_structures: dict[Type | InternedTypeId, ParseStructure] = {}
        # Each trait's instances by the constructor of their first argument, built on demand.
        self._instance_heads: dict[DeclId, dict[object, list[InstanceDef]]] = {}
        self._record_fields_cache: dict[
            DeclId, dict[RecordType | InternedTypeId, Mapping[str, Type]]
        ] = {}
        self._enum_members_cache: dict[
            DeclId, dict[EnumType | InternedTypeId, tuple[RecordType, ...]]
        ] = {}
        self._enum_member_names_cache: dict[
            DeclId, dict[EnumType | InternedTypeId, Mapping[str, RecordType]]
        ] = {}
        self._enum_member_by_decl_cache: dict[
            DeclId, dict[EnumType | InternedTypeId, Mapping[DeclId, RecordType]]
        ] = {}
        # Keys the four caches above, so types differing in aliases never share an entry.
        self._cache_keys = TypePool()
        self._show_analyses: dict[Type | InternedTypeId, object] = {}
        # Exceptions are non-generic, so (unlike record_fields/enum_members)
        # there is no type_args substitution — the memo is keyed directly by
        # declaration identity, one entry per exception.
        self._exception_fields_cache: dict[DeclId, Mapping[str, Type]] = {}
        # Memo for exception_field_defs: the field-declaring links of each chain.
        self._exception_field_links_cache: dict[DeclId, tuple[TypeDef, ...]] = {}
        # Memo for field_external_names's exception branch — same keying convention.
        self._exception_external_names_cache: dict[DeclId, Mapping[str, ExternalName]] = {}
        # Memo for field_kinds's exception branch — same keying convention as
        # _exception_fields_cache above.
        self._exception_field_kinds_cache: dict[DeclId, tuple[tuple[str, ParamZone], ...]] = {}
        # Memo for field_has_default's exception branch — same keying convention.
        self._exception_field_has_default_cache: dict[DeclId, tuple[tuple[str, bool], ...]] = {}
        # Bare name -> the handle of a standard-library ``builtin exception``,
        # published by its shell registration (see
        # :meth:`declare_standard_builtin_exception`). Not a cache of ``_defs``
        # and never invalidated from it: it records identities, which are known
        # a whole phase earlier than the definitions they name. Scoped to the
        # compile that publishes it and deliberately not carried by
        # :meth:`merge_from`, so a table seeded from another one starts empty
        # here; :meth:`exception_root`'s fallback over ``_defs`` answers with
        # the same identity until the next check re-runs the shells.
        self._standard_builtin_exceptions: dict[str, ExceptionType] = {}
        # Whole-table indexes over the live standard-library builtin declarations.
        # Both answer questions about what the session declares as a whole, so
        # they are invalidated wholesale like the fixpoints below.
        self._standard_builtins: dict[str, TypeDef] | None = None
        self._opaque_ids: frozenset[DeclId] | None = None
        # Methods are independent plain declaration data, keyed by their
        # nominal owner's identity rather than by an import environment. Each
        # name preserves every declaration identity that contributes it.
        self._methods: dict[DeclId, dict[str, dict[DeclKey, MethodDef]]] = {}
        self._builtin_methods: dict[str, dict[str, dict[DeclKey, MethodDef]]] = {}
        # Declaration key -> the candidate map holding it, by receiver. Registering
        # a method first retires its declaration from every current receiver, so
        # besides superseded ones, which keep theirs, a key has one receiver.
        self._method_sites: dict[DeclKey, dict[DeclId | str, dict[DeclKey, MethodDef]]] = {}
        # Whole-table declaration-flags fixpoint (see :meth:`nominal_satisfies`),
        # one result per DataProperty, computed lazily on first use and
        # invalidated (cleared) whenever a declaration is added, removed, or
        # overwritten.
        self._declaration_flags_cache: dict[DataProperty, DeclarationFlags] = {}
        # Concrete nominal types whose successful Hashable checks may be used
        # by retained REPL code. Merged with declaration state across entries.
        self._hashable_proofs: set[RecordType | EnumType | ExceptionType] = set()
        self._verdicts: dict[tuple[object, int], tuple[Type, bool]] | None = None
        # Member declaration id -> the enums declaring or referencing it, in
        # registration order. A referenced member belongs to several enums, so
        # this is multi-valued. Whole-table, rebuilt on any registration change.
        self._member_enum_owners: dict[DeclId, tuple[DeclId, ...]] | None = None
        # Whole-table finiteness fixpoint (see :meth:`has_finite_schema`),
        # cached and invalidated the same way as ``_declaration_flags_cache``.
        self._finite_closure: FiniteClosure | None = None
        self._show_closure: FiniteClosure | None = None
        self._growth: Mapping[DeclId, Growth] | None = None
        # Shapes of declarations, memoised for cast classification and
        # invalidated like the fixpoints they read.
        self._shape_builder: ShapeBuilder | None = None
        # Whole-table relevant type parameters, shared by both fixpoints.
        self._relevant_params: Mapping[DeclId, frozenset[str]] | None = None
        # Exception declaration id -> its direct children's ids, built in one
        # pass over ``_defs``. Whole-table, rebuilt on any registration
        # change; feeds :meth:`exception_nesting`.
        self._exception_children: dict[DeclId, tuple[DeclId, ...]] | None = None
        # The same hierarchy numbered depth-first; invalidated alongside it.
        self._exception_nesting: ExceptionNesting | None = None
        # Enum identity -> its inline members by terminal name, each as the
        # enum's type parameters and the member's handle template over
        # them. Declaration shells declare
        # them a phase before the enum's body registers (see
        # :meth:`declare_inline_member`); a superseded enum keeps its own.
        self._inline_members: dict[DeclId, dict[str, tuple[tuple[str, ...], RecordType]]] = {}
        # (module, enum scope path) -> names of every inline-member record
        # declaration ever registered there, superseded ones included.
        self._inline_member_names: dict[tuple[ModuleId, tuple[str, ...]], dict[str, None]] = {}

    def __getstate__(self) -> dict[str, object]:
        """Persist the table without the memos that are rebuilt on demand.

        Those keyed by instantiation go too: their keys are identities of pooled objects.
        """
        state: dict[str, object] = {
            **cast(dict[str, object], self.__dict__),
            "_shape_builder": None,
            "_record_fields_cache": {},
            "_enum_members_cache": {},
            "_enum_member_names_cache": {},
            "_enum_member_by_decl_cache": {},
            "_show_analyses": {},
            "_parse_structures": {},
            "_instance_heads": {},
        }
        del state["_cache_keys"]
        return state

    def __setstate__(self, state: dict[str, object]) -> None:
        cast(dict[str, object], self.__dict__).update(state)
        self._cache_keys = TypePool()

    def fork(self) -> TypeTable:
        """Copy declaration state and valid caches into an independent table.

        Frozen definitions, handles, tuples and whole-table analysis results
        are reusable. Mutable indexes, memo buckets and returned field/member
        mappings are copied; method-site links must point into the new buckets.
        Shell publications remain compile-local, as with :meth:`merge_from`.
        """
        result = TypeTable()
        result._defs = self._defs.copy()
        result._name_index = self._name_index.copy()
        result._orphaned = self._orphaned.copy()
        result._traits = self._traits.copy()
        result._trait_name_index = self._trait_name_index.copy()
        result._aliases = self._aliases.copy()
        result._alias_name_index = self._alias_name_index.copy()
        result._trait_methods_by_name = {
            name: ids.copy() for name, ids in self._trait_methods_by_name.items()
        }
        result._type_generations = {key: ids.copy() for key, ids in self._type_generations.items()}
        result._trait_generations = {
            key: ids.copy() for key, ids in self._trait_generations.items()
        }
        result._trait_bindings = self._trait_bindings.copy()
        result._builtin_declarations = self._builtin_declarations.copy()
        result._instances = {trait: found.copy() for trait, found in self._instances.items()}
        result._instances_by_decl = self._instances_by_decl.copy()
        result._replaced_instances = self._replaced_instances.copy()
        result._hashable_proofs = self._hashable_proofs.copy()
        result._inline_members = {
            key: members.copy() for key, members in self._inline_members.items()
        }
        result._inline_member_names = {
            key: names.copy() for key, names in self._inline_member_names.items()
        }
        result._cache_keys = self._cache_keys
        result._record_fields_cache = {
            key: {handle: dict(fields) for handle, fields in bucket.items()}
            for key, bucket in self._record_fields_cache.items()
        }
        result._enum_members_cache = {
            key: bucket.copy() for key, bucket in self._enum_members_cache.items()
        }
        result._enum_member_names_cache = {
            key: {handle: dict(names) for handle, names in bucket.items()}
            for key, bucket in self._enum_member_names_cache.items()
        }
        result._enum_member_by_decl_cache = {
            key: {handle: dict(members) for handle, members in bucket.items()}
            for key, bucket in self._enum_member_by_decl_cache.items()
        }
        result._exception_fields_cache = {
            key: dict(fields) for key, fields in self._exception_fields_cache.items()
        }
        result._exception_field_links_cache = self._exception_field_links_cache.copy()
        result._exception_external_names_cache = {
            key: dict(names) for key, names in self._exception_external_names_cache.items()
        }
        result._exception_field_kinds_cache = self._exception_field_kinds_cache.copy()
        result._exception_field_has_default_cache = self._exception_field_has_default_cache.copy()

        def copy_methods[K: DeclId | str](
            index: dict[K, dict[str, dict[DeclKey, MethodDef]]],
        ) -> dict[K, dict[str, dict[DeclKey, MethodDef]]]:
            copied = {
                key: {name: candidates.copy() for name, candidates in methods.items()}
                for key, methods in index.items()
            }
            for receiver, methods in copied.items():
                for candidates in methods.values():
                    for declaration_key in candidates:
                        result._method_sites.setdefault(declaration_key, {})[receiver] = candidates
            return copied

        result._methods = copy_methods(self._methods)
        result._builtin_methods = copy_methods(self._builtin_methods)
        # Analyses publish frozen results with read-only mappings; invalidation
        # replaces these values, never mutates them. Copy only the mutable memo.
        result._declaration_flags_cache = self._declaration_flags_cache.copy()
        result._finite_closure = self._finite_closure
        result._show_closure = self._show_closure
        result._growth = self._growth
        result._opaque_ids = self._opaque_ids
        result._standard_builtins = (
            None if self._standard_builtins is None else self._standard_builtins.copy()
        )
        result._member_enum_owners = (
            None if self._member_enum_owners is None else self._member_enum_owners.copy()
        )
        result._relevant_params = (
            None if self._relevant_params is None else dict(self._relevant_params)
        )
        result._exception_children = (
            None if self._exception_children is None else self._exception_children.copy()
        )
        nesting = self._exception_nesting
        result._exception_nesting = (
            None
            if nesting is None
            else ExceptionNesting(dict(nesting.pre), dict(nesting.end), dict(nesting.depth))
        )
        return result

    def register(self, typedef: TypeDef) -> None:
        """Register *typedef* under its own declaration identity.

        A registered declaration always carries an identity: when
        self-validation is enabled, a *typedef* whose ``decl_node_id`` is
        ``NO_DECL_ID`` is rejected outright — an unregistered identity would
        otherwise silently pass ``TypeTable.register`` and leave every later
        identity-keyed lookup for it (including a fresh, unrelated caller
        that also forgot to stamp one) irretrievable.

        Registering a *different* definition under an already-registered
        identity is an internal invariant violation — every declaration is
        built exactly once, so, when self-validation is enabled, this raises
        ``AssertionError`` rather than a user-facing diagnostic. Re-checking
        the identical declaration again (e.g. the REPL re-checking a promoted
        entry against a fresh environment, or the program pre-pass and the
        per-module check both building the same module) is expected and is
        silently accepted. With self-validation disabled (the production
        path), a re-registration under an existing identity is always
        silently accepted, matching declaration reuse rather than
        re-verifying it.

        Registering a new identity under a name path that another identity
        already occupies does not remove the older declaration — it stays
        registered, and retrievable by its own identity — but repoints the
        name index (:meth:`get`) at the registered one: a name is a pointer
        to the declaration that most recently claimed it, not the
        declaration itself. Registering an already-registered identity
        reclaims its name path the same way, which is how a caller restores
        a name to a declaration that a since-discarded one took over.

        When self-validation is enabled, also rejects a *typedef* whose
        ``field_has_default`` does not have one entry per ``fields`` entry —
        the same positional-pairing invariant :meth:`field_kinds` relies on,
        but caught immediately here rather than as a distant ``zip(...,
        strict=True)`` failure the first time some unrelated caller reads
        :meth:`field_has_default` for it.
        """
        if self_validation_enabled() and typedef.decl_node_id == NO_DECL_ID:
            raise AssertionError(
                f"cannot register a TypeDef with no declaration identity: {typedef!r}"
            )
        if self_validation_enabled() and len(self._own_field_has_default(typedef)) != len(
            typedef.fields
        ):
            raise AssertionError(
                f"TypeDef {typedef.name!r} declares {len(typedef.fields)} field(s) but "
                f"field_has_default has {len(typedef.field_has_default or ())} entries: "
                f"{typedef!r}"
            )
        decl_id = typedef.decl_node_id
        existing = self._defs.get(decl_id)
        self._claim_name(self._name_index, typedef.declaration_key, decl_id)
        if existing is None:
            self._defs[decl_id] = typedef
            self._type_generations.setdefault(typedef.declaration_key, []).append(decl_id)
            self._note_inline_member_record(typedef)
            if typedef.kind == "enum":
                member_path = (*typedef.scope_path, typedef.name)
                for member in typedef.members:
                    if member.module_id == typedef.module_id and member.scope_path == member_path:
                        self.declare_inline_member(decl_id, typedef.type_params, member)
            self._invalidate_table_analyses()
            return
        if self_validation_enabled() and existing != typedef:
            raise AssertionError(
                f"conflicting TypeDef registration for identity {decl_id!r}: "
                f"{existing!r} is already registered, got {typedef!r}"
            )

    def _name_indexes(self) -> tuple[dict[DeclKey, DeclId], ...]:
        """Return the indexes of the nominal types, aliases and traits holding a name path."""
        return self._name_index, self._alias_name_index, self._trait_name_index

    def _claim_name(self, index: dict[DeclKey, DeclId], key: DeclKey, decl_id: DeclId) -> None:
        """Give the declaration *decl_id* of *index*'s kind the name path *key* alone."""
        for other in self._name_indexes():
            other.pop(key, None)
        index[key] = decl_id

    def register_alias(self, alias: AliasDef) -> None:
        """Register *alias* under its identity, superseding whatever holds its name path."""
        self._store_alias(alias)
        self._claim_name(self._alias_name_index, alias.declaration_key, alias.decl_node_id)

    def _store_alias(self, alias: AliasDef) -> None:
        """Store *alias* under its identity, keeping a resolved body it does not carry."""
        stored = self._aliases.get(alias.decl_node_id)
        if stored is None:
            self._type_generations.setdefault(alias.declaration_key, []).append(alias.decl_node_id)
        if stored is None or alias.body is not None:
            self._aliases[alias.decl_node_id] = alias

    def define_alias(self, decl_id: DeclId, body: Type, type_params: tuple[str, ...]) -> None:
        """Record the resolved target of the registered alias *decl_id*, over *type_params*."""
        self._aliases[decl_id] = replace(self._aliases[decl_id], type_params=type_params, body=body)

    def alias_body(self, alias: AliasRef) -> tuple[Type, tuple[str, ...]]:
        """Return the target *alias* stands for and the parameters it is over.

        *alias* is one a checked type carries: a declared alias with its target resolved, a
        builtin one no source declares, or that of :data:`GROWN`.
        """
        declared = self._aliases.get(alias.decl_id)
        if declared is None:
            target = BUILTIN_ALIAS_TYPES.get(alias.name, UnitType())
            return with_aliases(target, ()), ()
        return cast(Type, declared.body), declared.type_params

    def alias_defs(self) -> Iterable[AliasDef]:
        """Every registered alias declaration, current or superseded."""
        return self._aliases.values()

    def _note_inline_member_record(self, typedef: TypeDef) -> None:
        """Index *typedef* by its enum's scope path when it is an inline member record."""
        if typedef.kind == "record" and typedef.is_inline_enum_member:
            key = (typedef.module_id, typedef.scope_path)
            self._inline_member_names.setdefault(key, {})[typedef.name] = None

    def inline_member_record_names(
        self, module_id: ModuleId, enum_scope_path: tuple[str, ...]
    ) -> tuple[str, ...]:
        """Return the names of every inline-member record registered under an enum's scope path."""
        return tuple(self._inline_member_names.get((module_id, enum_scope_path), ()))

    def declare_inline_member(
        self, enum_id: DeclId, type_params: tuple[str, ...], member: RecordType
    ) -> None:
        """Record *member*'s handle template as an inline member of enum *enum_id*.

        *member*'s type arguments range over the enum's *type_params*. The
        builder declares each member from its shell, before the enum's body
        registers, so :meth:`inline_member` answers while bodies are resolved.
        """
        self._inline_members.setdefault(enum_id, {})[member.name] = (type_params, member)

    def inline_member(self, owner: EnumType, name: str) -> RecordType:
        """Return *owner*'s inline member *name* at *owner*'s type arguments.

        Scope decides owner-member selection for every position and rejects
        any spelling naming no such member before this is ever called, so
        *name* always names a declared member of *owner* here.
        """
        type_params, member = self._inline_members[owner.decl_id][name]
        return substitute(member, dict(zip(type_params, owner.type_args, strict=True)))

    def declares_inline_member(self, enum_id: DeclId, record_decl_id: DeclId) -> bool:
        """Return whether enum *enum_id* declares *record_decl_id* inline, not by reference."""
        return any(
            member.decl_id == record_decl_id
            for _type_params, member in self._inline_members.get(enum_id, {}).values()
        )

    def register_trait(self, trait: TraitDef) -> None:
        """Register *trait* under its identity and claim its name path.

        Registering the identity again replaces the declaration: a shell first, then the
        same trait with its supertraits, then with its members.
        """
        if trait.decl_node_id not in self._traits:
            self._trait_generations.setdefault(trait.declaration_key, []).append(trait.decl_node_id)
        self._store_trait(trait)
        self._claim_name(self._trait_name_index, trait.declaration_key, trait.decl_node_id)

    def _store_trait(self, trait: TraitDef) -> None:
        """Store *trait* under its identity and index its methods."""
        self._traits[trait.decl_node_id] = trait
        for member in trait.self_members():
            self._trait_methods_by_name.setdefault(member.name, set()).add(trait.decl_node_id)

    def bind_builtin_trait(self, binding: TraitBinding) -> None:
        """Make the ``builtin trait`` declaration of *binding* the seeded def of its host trait.

        No second def is registered: the name path and the declaration id both resolve to the
        reserved one (:meth:`trait_named`, :meth:`trait_declared_at`), which takes the
        declaration's members.
        """
        self._trait_bindings[binding.decl_id] = binding
        self._claim_name(self._trait_name_index, binding.key, RESERVED_TRAIT_IDS[binding.kind])
        self._install_builtin_trait(binding)

    def _install_builtin_trait(self, binding: TraitBinding) -> None:
        """Give the seeded def of *binding*'s trait its members."""
        reserved = RESERVED_TRAIT_IDS[binding.kind]
        self._builtin_declarations[reserved] = binding
        self._store_trait(replace(self._traits[reserved], members=binding.members))

    def trait_source_key(self, trait_id: DeclId) -> DeclKey:
        """Return the name path of the source of the trait *trait_id*.

        A builtin trait's is its bound declaration's, if it has one.
        """
        binding = self._builtin_declarations.get(trait_id)
        if binding is None:
            return self._traits[trait_id].declaration_key
        return binding.key

    def trait_source_id(self, trait_id: DeclId) -> DeclId:
        """Return the declaration id of the source of the trait *trait_id*.

        A builtin trait's is its bound declaration's, if it has one.
        """
        binding = self._builtin_declarations.get(trait_id)
        return trait_id if binding is None else binding.decl_id

    def trait_declared_at(self, decl_id: DeclId) -> TraitDef | None:
        """Return the trait a scope-resolved declaration id names, if it names one.

        The one reader of declaration ids scope resolves; a handle's own ``decl_id`` is
        already the trait's identity and indexes :meth:`traits_by_id`.
        """
        binding = self._trait_bindings.get(decl_id)
        return self._traits.get(decl_id if binding is None else RESERVED_TRAIT_IDS[binding.kind])

    def trait_bindings(self) -> tuple[TraitBinding, ...]:
        """Return every bound ``builtin trait`` declaration."""
        return tuple(self._trait_bindings.values())

    def rewind_name_from(self, previous: TypeTable, key: DeclKey) -> None:
        """Undo an unpromoted declaration's claim of *key*, restoring *previous*'s.

        A declaration *previous* does not hold there never took effect
        (:meth:`orphan`), of whichever kind; it stays registered under its own identity.
        A builtin trait declared at *key* gets *previous*'s members back.
        """
        for reserved, binding in tuple(self._builtin_declarations.items()):
            if binding.key != key:
                continue
            restored = previous._builtin_declarations.get(reserved)
            if restored is None:
                del self._builtin_declarations[reserved]
                self._traits[reserved] = replace(self._traits[reserved], members=())
            else:
                self._install_builtin_trait(restored)
        for index, survivors in zip(self._name_indexes(), previous._name_indexes(), strict=True):
            claimed = index.get(key)
            if claimed is not None and claimed != survivors.get(key):
                # A host trait's seeded identity is no entry's declaration.
                if claimed not in RESERVED_TRAIT_IDS.values():
                    self.orphan(claimed)
                index.pop(key, None)
        for index, survivors in zip(self._name_indexes(), previous._name_indexes(), strict=True):
            if key in survivors:
                self._claim_name(index, key, survivors[key])

    def register_instance(self, instance: InstanceDef) -> None:
        """Register *instance* under the trait it provides, replacing its own identity."""
        self._instances.setdefault(instance.head.decl_id, {})[instance.decl_node_id] = instance
        self._instances_by_decl[instance.decl_node_id] = instance
        self._forget_show_analyses()
        self._parse_structures.clear()
        self._instance_heads.clear()

    def supersede_instance(self, instance: InstanceDef, by: InstanceDef | None = None) -> None:
        """Stop *instance* from being a candidate; it stays declared, with its checked header.

        *by* is the instance of another declaration key that replaces it, which a rewind of
        *by* brings back.
        """
        del self._instances[instance.head.decl_id][instance.decl_node_id]
        self._forget_show_analyses()
        self._parse_structures.clear()
        self._instance_heads.clear()
        if by is not None:
            self._replaced_instances[instance.decl_node_id] = by.decl_node_id

    def forget_replaced_instances(self) -> None:
        """Drop the replacements earlier entries recorded; only the current entry can be rewound."""
        self._replaced_instances.clear()

    def rewind_instances_from(
        self,
        previous: TypeTable,
        keys: Collection[DeclKey],
        overlaps: Callable[[TraitType, TraitType], bool],
    ) -> None:
        """Undo the instances declared under *keys*, restoring *previous*'s that they replaced.

        One whose head *overlaps* that of a surviving candidate is not restored as a candidate.
        """
        undone = set()
        for instance in self.instances():
            if instance.declaration_key in keys:
                self.supersede_instance(instance)
                del self._instances_by_decl[instance.decl_node_id]
                undone.add(instance.decl_node_id)
        for instance in previous.instances():
            if (
                instance.declaration_key in keys
                or self._replaced_instances.get(instance.decl_node_id) in undone
            ) and not any(
                overlaps(instance.head, other.head)
                for other in self.instances_of(instance.head.decl_id)
            ):
                self.register_instance(instance)

    def cached_parse_structure(
        self, typ: Type, build: Callable[[], ParseStructure]
    ) -> ParseStructure:
        """Return the parse structure of *typ* built without givens, *build* making it on
        first use.
        """
        key = self._cache_keys.exact_key(typ)
        if (structure := self._parse_structures.get(key)) is None:
            structure = self._parse_structures[key] = build()
        return structure

    def instances_matching(self, trait: DeclId, argument: Type) -> Iterator[InstanceDef]:
        """Iterate the instances of *trait* whose head's first argument may match *argument*:
        those of its type constructor, and those of a variable.
        """
        if (heads := self._instance_heads.get(trait)) is None:
            heads = self._instance_heads[trait] = {}
            for instance in self.instances_of(trait):
                key = _head_constructor(instance.head.type_args[0])
                heads.setdefault(key, []).append(instance)
        yield from heads.get(_head_constructor(argument), ())
        if not isinstance(argument, TypeVarType):
            yield from heads.get(TypeVarType, ())

    def instances_of(self, trait: DeclId) -> tuple[InstanceDef, ...]:
        """Return every instance of the trait declared as *trait*, in registration order."""
        return tuple(self._instances.get(trait, {}).values())

    def instance_declared_at(self, decl_node_id: DeclId) -> InstanceDef | None:
        """Return the instance whose declaration is *decl_node_id*, if one is registered."""
        return self._instances_by_decl.get(decl_node_id)

    def instances(self) -> tuple[InstanceDef, ...]:
        """Return every registered instance, trait by trait in registration order."""
        return tuple(instance for found in self._instances.values() for instance in found.values())

    def trait_named(self, key: DeclKey) -> TraitDef | None:
        """Return the newest trait registered under the name path *key*, if any."""
        decl_id = self._trait_name_index.get(key)
        return None if decl_id is None else self._traits[decl_id]

    def show_analysis[R](self, typ: Type, analyze: Callable[[], R]) -> R:
        """Return what *analyze* finds about showing *typ*.

        It is memoized per type and its aliases until a declaration or instance changes, and
        every caller must pass the same analysis.
        """
        key = self._cache_keys.exact_key(typ)
        if key not in self._show_analyses:
            self._show_analyses[key] = analyze()
        return cast("R", self._show_analyses[key])

    def show_closure(self) -> "FiniteClosure":
        """Return the finiteness of the types show plans expand."""
        if self._show_closure is None:
            from agnette.agl.semantics.analyses import compute_show_closure

            heads = self._show_instance_heads()
            # The declarations whose every application has an instance, and the aliases.
            custom = frozenset(
                head.decl_id
                for head in heads
                if isinstance(head, (RecordType, EnumType)) and not head.aliases
            )
            aliases = frozenset(head.aliases[0].decl_id for head in heads if head.aliases)
            self._show_closure = compute_show_closure(self, custom, aliases)
        return self._show_closure

    def exact_type_key(self, typ: Type) -> object:
        """Return a key equal for types alike in structure and aliases."""
        return self._cache_keys.exact_key(typ)

    def _show_instance_heads(self) -> tuple[Type, ...]:
        """Return the types the ``Show`` instances are of."""
        instances = self._instances.get(RESERVED_TRAIT_IDS[BuiltinTrait.SHOW], {})
        return tuple(instance.head.type_args[0] for instance in instances.values())

    def has_instances(self, kind: BuiltinTrait) -> bool:
        """Whether the builtin trait *kind* is declared and has an instance."""
        return bool(self._instances.get(RESERVED_TRAIT_IDS[kind]))

    def builtin_trait(self, kind: BuiltinTrait, type_args: tuple[Type, ...] = ()) -> TraitType:
        """Return the builtin trait *kind* applied to *type_args*."""
        return self._traits[RESERVED_TRAIT_IDS[kind]].handle(type_args)

    def builtin_trait_kind(self, trait: TraitType) -> BuiltinTrait | None:
        """Return the builtin trait *trait* applies, ``None`` for a user trait."""
        return self._traits[trait.decl_id].builtin

    def is_implied(self, trait: DeclId) -> bool:
        """Whether *trait* is one every type has."""
        kind = self._traits[trait].builtin
        return kind is not None and kind.implied

    def traits_by_id(self) -> Mapping[DeclId, TraitDef]:
        """Return every registered trait by identity, as a read-only view."""
        return MappingProxyType(self._traits)

    def traits(self) -> tuple[TraitDef, ...]:
        """Return every registered trait in registration order."""
        return tuple(self._traits.values())

    def _is_current_trait(self, trait: TraitDef) -> bool:
        """Whether no later declaration of the trait's name path supersedes it."""
        key = self.trait_source_key(trait.decl_node_id)
        return self._trait_name_index.get(key) == trait.decl_node_id

    def trait_methods_named(self, name: str) -> tuple[DeclId, ...]:
        """Return the identities of the current traits with a method *name*, in name path order.

        A trait has one when it declares a self-member of that name or a derived method
        (:meth:`register_method`) is registered for it.
        """
        current = (
            trait_id
            for trait_id in self._trait_methods_by_name.get(name, ())
            if self._is_current_trait(self._traits[trait_id])
        )
        return tuple(sorted(current, key=self._trait_path))

    def _trait_path(self, trait_id: DeclId) -> tuple[tuple[str, ...], tuple[str, ...], str]:
        trait = self._traits[trait_id]
        return trait.module_id.segments, trait.scope_path, trait.name

    def get(
        self, module_id: ModuleId, name: str, scope_path: tuple[str, ...] = ()
    ) -> TypeDef | None:
        """Return the newest registered ``TypeDef`` for a name path, via the name index."""
        decl_id = self._name_index.get((module_id, scope_path, name))
        return None if decl_id is None else self._defs[decl_id]

    def named(self, module_id: ModuleId, name: str, scope_path: tuple[str, ...] = ()) -> TypeDef:
        """Return the newest ``TypeDef`` registered for a name path a checked program declares."""
        return self._defs[self._name_index[(module_id, scope_path, name)]]

    def typedef_of(self, decl_id: DeclId) -> TypeDef:
        """Return the ``TypeDef`` registered for a declaration a checked program declares."""
        return self._defs[decl_id]

    def has_typedef(self, decl_id: DeclId) -> bool:
        """Whether a ``TypeDef`` is registered for *decl_id*."""
        return decl_id in self._defs

    def member_owner_id(
        self, module_id: ModuleId, name: str, scope_path: tuple[str, ...] = ()
    ) -> DeclId:
        """Return the identity of the trait or nominal type declared at a name path."""
        trait = self.trait_named((module_id, scope_path, name))
        return (
            self.named(module_id, name, scope_path).decl_node_id
            if trait is None
            else trait.decl_node_id
        )

    def member_owner_def(self, decl_id: DeclId) -> TypeDef | TraitDef:
        """Return the declaration of the member owner *decl_id*: a trait or a nominal type."""
        trait = self.trait_declared_at(decl_id)
        return self._defs[decl_id] if trait is None else trait

    def declaration_by_id(self, decl_id: DeclId) -> TypeDef | TraitDef | AliasDef | None:
        """Return the type, trait or alias declared as *decl_id*, current or superseded."""
        return self._defs.get(decl_id) or self._traits.get(decl_id) or self._aliases.get(decl_id)

    def get_by_id(self, decl_id: DeclId) -> TypeDef | None:
        """Return the registered ``TypeDef`` for *decl_id*, or ``None`` if unregistered.

        Unlike :meth:`get`, this reaches a superseded declaration directly by
        its own identity, independent of whichever declaration the name index
        currently points a shared name path at.
        """
        return self._defs.get(decl_id)

    def orphan(self, decl_id: DeclId) -> None:
        """Record that *decl_id*'s declaration never took effect, and release its name.

        For a declaration an incremental entry failed before promoting (see
        :meth:`~agnette.agl.typecheck.env.TypeEnvironment.rewind_from`).
        No value of one can exist — a later item of the same entry could not
        have promoted either — so nothing may resolve to it and no
        whole-table query about what the session declares may answer with it
        (:meth:`builtin_declaration`, and the exception descendant scan behind
        member-conflict diagnostics) or number the declarations of a name path.

        This is emphatically NOT what a redeclaration does: a SUPERSEDED
        declaration stays live here, because values built from it survive and
        its own members still constrain what may be declared around it. Only
        a caller that knows a declaration never took effect may orphan it.

        The declaration itself stays registered under its own identity. The
        link image's nominal descriptors are DERIVED from this table on every
        lowering (``lower.program``), so a declaration that vanished outright
        would strand the descriptor the failed entry already linked, leaving
        it claiming a name path it no longer holds. Releasing the name
        instead lets the next lowering correct that descriptor.

        *decl_id* must be a registered type, alias or trait.
        """
        declaration = self.declaration_by_id(decl_id)
        assert declaration is not None
        self._orphaned.add(decl_id)
        key = declaration.declaration_key
        for index in self._name_indexes():
            if index.get(key) == decl_id:
                del index[key]
        self._invalidate_cache_for(decl_id)

    def is_current(self, declaration: TypeDef | TraitDef | AliasDef) -> bool:
        """Return whether *declaration*'s identity is the one its name path currently resolves to.

        Answers "does this identity currently bear its name path?" via the
        name index (see the class and module docstrings) rather than via
        insertion order: a superseded declaration and a declaration from an
        unpromoted REPL entry both remain registered under their own
        identity (:meth:`get_by_id` still reaches them), but neither one is
        what :meth:`get` resolves their shared name path to any more, so
        this returns ``False`` for both. An inline member record is superseded
        with the enum declaring it, whether or not a later enum declares the name.
        """
        match declaration:
            case TypeDef(is_inline_enum_member=True):
                enum_def = self._declaring_enum(declaration)
                return self._name_index.get(enum_def.declaration_key) == enum_def.decl_node_id
            case TypeDef():
                index = self._name_index
            case AliasDef():
                index = self._alias_name_index
            case _:
                index = self._trait_name_index
        return index.get(declaration.declaration_key) == declaration.decl_node_id

    def _supersession_label(self, decl_id: DeclId) -> str:
        """Return ``#n`` for a declaration its name path no longer resolves to, else ``""``.

        ``n`` counts the declarations the session kept under that path (of one kind: types and
        aliases, or traits), oldest first, so each earlier declaration of a redeclared name spells
        apart from the current one and from the others; one released after its entry failed
        (:meth:`orphan`) counts for nothing, as does an identity this table does not declare. A
        host-reserved type precedes every declaration of its name, and is superseded once the
        session loads one.
        """
        declaration = self.declaration_by_id(decl_id)
        if (
            isinstance(declaration, TypeDef)
            and declaration.module_id.is_reserved
            and self.builtin_declaration(declaration.name) is not None
        ):
            return "#1"
        if declaration is None or self.is_current(declaration):
            return ""
        generations = (
            self._trait_generations if isinstance(declaration, TraitDef) else self._type_generations
        )
        kept = [
            earlier
            for earlier in generations[declaration.declaration_key]
            if earlier == decl_id or earlier not in self._orphaned
        ]
        return f"#{kept.index(decl_id) + 1}"

    def spelling_labels(self, decl_id: DeclId) -> NominalLabels:
        """Return the labels marking declaration *decl_id* in a spelling.

        See :class:`~agnette.agl.modules.ids.NominalLabels`. An inline member record is named
        through its enum, so the label of a superseded enum marks the enum's segment and the
        record's own name stays unmarked.
        """
        typedef = self._defs.get(decl_id)
        if typedef is not None and typedef.is_inline_enum_member:
            enum_def = self._declaring_enum(typedef)
            return NominalLabels(owner=self._supersession_label(enum_def.decl_node_id))
        return NominalLabels(name=self._supersession_label(decl_id))

    def _declaring_enum(self, member: TypeDef) -> TypeDef:
        """Return the enum declaring the inline *member* record."""
        owner = (member.module_id, member.scope_path)
        return next(
            enum_def
            for enum_def in self._enum_defs_owning_id(member.decl_node_id)
            if (enum_def.module_id, (*enum_def.scope_path, enum_def.name)) == owner
        )

    def is_nameable(self, typ: Type) -> bool:
        """Return whether source can write *typ*: nothing in it is unknown or superseded."""
        for part in iter_displayed_types(typ):
            if isinstance(part, InferenceVarType) and not part.aliases:
                return False
            if (decl_id := spelled_declaration(part)) is not None:
                declaration = self.declaration_by_id(decl_id)
                if declaration is not None and not self.is_current(declaration):
                    return False
        return True

    @staticmethod
    def _method_sort_key(method: MethodDef) -> tuple[tuple[str, ...], tuple[str, ...], str]:
        return method.module_id.segments, method.scope_path, method.name

    @classmethod
    def _method_level(cls, methods: Mapping[DeclKey, MethodDef]) -> tuple[MethodDef, ...]:
        return tuple(sorted(methods.values(), key=cls._method_sort_key))

    def _remove_method_declaration(self, receiver: DeclId | str, declaration_key: DeclKey) -> None:
        """Remove the method *declaration_key* names from *receiver*."""
        del self._method_sites[declaration_key].pop(receiver)[declaration_key]

    def _is_superseded_receiver(self, receiver: DeclId | str) -> bool:
        if isinstance(receiver, str):
            return False
        declaration = self.declaration_by_id(receiver)
        return declaration is not None and not self.is_current(declaration)

    def _forget_methods_of(self, decl_id: DeclId) -> None:
        """Drop every method a superseded declaration owns, index included."""
        for candidates in self._methods.pop(decl_id, {}).values():
            for key in candidates:
                del self._method_sites[key][decl_id]

    def _file_method(
        self,
        receiver: DeclId | str,
        candidates: dict[DeclKey, MethodDef],
        method: MethodDef,
    ) -> None:
        """Move *method*'s declaration into *receiver*'s *candidates*.

        A superseded type or trait keeps the method it declared under the same path.
        """
        key = method.declaration_key
        if candidates.get(key) is method:
            return
        sites = self._method_sites.setdefault(key, {})
        for holder in tuple(sites):
            if not self._is_superseded_receiver(holder):
                self._remove_method_declaration(holder, key)
        candidates[key] = method
        sites[receiver] = candidates

    def _put_method(self, decl_id: DeclId, method: MethodDef) -> None:
        if decl_id in self._traits:
            self._trait_methods_by_name.setdefault(method.name, set()).add(decl_id)
        self._file_method(
            decl_id, self._methods.setdefault(decl_id, {}).setdefault(method.name, {}), method
        )

    def register_method(self, owner: NominalOwner | TraitType, method: MethodDef) -> None:
        """Register *method* under a nominal type, or under a trait for a derived method."""
        self._put_method(owner.decl_id, method)

    def derived_methods(self, trait: DeclId, name: str) -> tuple[MethodDef, ...]:
        """Return the derived methods named *name* declared for the trait *trait*."""
        return self._method_level(self._methods.get(trait, {}).get(name, {}))

    def register_builtin_method(self, constructor: str, method: MethodDef) -> None:
        """Register *method* under a built-in receiver type constructor."""
        self._file_method(
            constructor,
            self._builtin_methods.setdefault(constructor, {}).setdefault(method.name, {}),
            method,
        )

    def rewind_methods_from(self, previous: TypeTable, declaration_ids: Collection[int]) -> None:
        """Undo the method registrations *declaration_ids* made, restoring *previous*'s.

        The method-table half of
        :meth:`~agnette.agl.typecheck.env.TypeEnvironment.rewind_from`, which is
        the only caller: methods are keyed by declaration identity here, so
        the declarations an entry did not promote name their own
        registrations directly.
        """
        removed = [
            (decl_id, name, method)
            for table in (self._methods, self._builtin_methods)
            for decl_id, methods in table.items()
            for name, candidates in methods.items()
            for method in candidates.values()
            if method.decl_node_id in declaration_ids
        ]
        declaration_keys = {method.declaration_key for _, _, method in removed}
        if not declaration_keys:
            return
        for receiver, _, method in removed:
            self._remove_method_declaration(receiver, method.declaration_key)
        for decl_id, methods in previous._methods.items():
            for candidates in methods.values():
                for key, method in candidates.items():
                    if key in declaration_keys:
                        self._put_method(decl_id, method)
        for constructor, methods in previous._builtin_methods.items():
            for candidates in methods.values():
                for key, method in candidates.items():
                    if key in declaration_keys:
                        self.register_builtin_method(constructor, method)
        for trait_id, name in {(d, n) for d, n, _ in removed if d in self._traits}:
            self._unindex_absent_trait_method(trait_id, name)

    def _unindex_absent_trait_method(self, trait_id: DeclId, name: str) -> None:
        """Drop *trait_id* from the index of *name* unless it still has a method of that name."""
        if self._methods.get(trait_id, {}).get(name) or self._traits[trait_id].self_members(name):
            return
        ids = self._trait_methods_by_name[name]
        ids.discard(trait_id)
        if not ids:
            del self._trait_methods_by_name[name]

    @staticmethod
    def _builtin_constructor(owner: Type) -> str | None:
        """Return the method-table key for a structural or scalar built-in type."""
        if isinstance(owner, ArrayType):
            return "array"
        if isinstance(owner, DictType):
            return "dict"
        if isinstance(owner, TextType):
            return "text"
        if isinstance(owner, JsonType):
            return "json"
        if isinstance(owner, IntType):
            return "int"
        if isinstance(owner, DecimalType):
            return "decimal"
        if isinstance(owner, BoolType):
            return "bool"
        return None

    def method_candidates(self, owner: NominalOwner | Type, name: str) -> tuple[MethodDef, ...]:
        """Return *owner*'s candidates for *name* as one flat selection level.

        A record's level is its own methods plus those of every counted
        owning enum (:meth:`owning_enums_for_selection`); an exception's
        level is its own plus every ancestor's (:meth:`ancestor_defs`,
        nearest first); an enum's level is its own methods only. Builtin
        receivers are flat by construction. No candidate has priority over
        another within the level — selection visibility and ambiguity are a
        caller concern.
        """
        constructor = self._builtin_constructor(owner)
        if constructor is not None:
            level = self._builtin_methods.get(constructor, {}).get(name, {})
            candidates = self._method_level(level)
            return tuple(
                candidate for candidate in candidates if method_receiver_applies(candidate, owner)
            )
        if not isinstance(owner, (RecordType, EnumType, ExceptionType)):
            return ()
        owner_ids: tuple[DeclId, ...] = (owner.decl_id,)
        if isinstance(owner, ExceptionType):
            owner_ids += tuple(base.decl_node_id for base in self.ancestor_defs(owner.decl_id))
        elif isinstance(owner, RecordType):
            owner_ids += tuple(
                enum_def.decl_node_id
                for enum_def, _bindings in self.owning_enums_for_selection(owner)
            )
        return tuple(
            method
            for decl_id in owner_ids
            for method in self._method_level(self._methods.get(decl_id, {}).get(name, {}))
        )

    def method_names(self, owner: Type) -> tuple[str, ...]:
        """Return, sorted, every name of a method some receiver type like *owner* may select.

        A name is no proof of a candidate for *owner* itself (:meth:`method_candidates`), nor
        that a trait of that name's method (:meth:`trait_methods_named`) applies to it.
        """
        constructor = self._builtin_constructor(owner)
        levels = (
            self._methods.values()
            if constructor is None
            else (self._builtin_methods.get(constructor, {}),)
        )
        return tuple(sorted({*self._trait_methods_by_name, *chain.from_iterable(levels)}))

    def declared_methods(self, owner_id: DeclId) -> Mapping[str, tuple[MethodDef, ...]]:
        """Return every method directly declared for each name on *owner_id*."""
        return {
            name: self._method_level(methods)
            for name, methods in self._methods.get(owner_id, {}).items()
            if methods
        }

    def _along_chain[V](
        self,
        decl_id: DeclId,
        cache: dict[DeclId, V],
        root: Callable[[], V],
        extend: Callable[[V, TypeDef], V],
    ) -> V:
        """Return the value *extend* builds along *decl_id*'s base chain, base first.

        Starts from ``root()`` before the hierarchy root and memoizes every link in
        *cache*, so each link extends its base's cached value and a hierarchy is
        walked once in all. The whole-program inhabitation fixpoint rejects a cyclic
        ``extends`` chain before any exception's fields are ever flattened, so the
        walk is finite; it is iterative because a chain may be deeper than the stack.
        """
        pending: list[DeclId] = []
        current: DeclId | None = decl_id
        while current is not None and current not in cache:
            pending.append(current)
            current = self._defs[current].base
        value = root() if current is None else cache[current]
        for pending_id in reversed(pending):
            value = extend(value, self._defs[pending_id])
            cache[pending_id] = value
        return value

    def exception_field_defs(self, decl_id: DeclId) -> tuple[TypeDef, ...]:
        """Return the links of *decl_id*'s exception base chain that declare fields.

        Base first, own def last; a link declaring no field is left out. The shared
        walk a caller outside this module uses to read its own per-declaration data
        (e.g. a lowered field default keyed by declaration identity) in the base-first
        order of the flattened accessors (:meth:`exception_fields`,
        :meth:`field_kinds`, :meth:`field_has_default`, :meth:`field_external_names`)
        without reimplementing the chain walk.
        """
        return self._along_chain(
            decl_id,
            self._exception_field_links_cache,
            tuple,
            lambda links, typedef: (*links, typedef) if typedef.fields else links,
        )

    def _ancestors(self, decl_id: DeclId) -> Iterator[TypeDef]:
        """Yield *decl_id*'s exception ancestors, nearest first; none for a non-exception."""
        typedef = self._defs[decl_id]
        if typedef.kind != "exception":
            return
        current = typedef.base
        while current is not None:
            ancestor = self._defs[current]
            yield ancestor
            current = ancestor.base

    def ancestor_defs(self, decl_id: DeclId) -> tuple[TypeDef, ...]:
        """Return *decl_id*'s exception ancestors, nearest first.

        Empty for a hierarchy root and for any non-exception declaration, so a
        caller checking inherited members needs no base-chain walk of its own.
        """
        return tuple(self._ancestors(decl_id))

    def is_exception_ancestor(self, ancestor_id: DeclId, decl_id: DeclId) -> bool:
        """Whether *ancestor_id* is in *decl_id*'s exception base chain."""
        return any(ancestor.decl_node_id == ancestor_id for ancestor in self._ancestors(decl_id))

    def _exception_children_index(self) -> Mapping[DeclId, tuple[DeclId, ...]]:
        """Return the memoized exception declaration id -> direct children ids index.

        Built in one pass over every registered exception, skipping an
        orphaned one on either end of the parent-child link (see
        :meth:`orphan`).
        """
        index = self._exception_children
        if index is None:
            built: dict[DeclId, list[DeclId]] = {}
            for decl_id, typedef in self._defs.items():
                if typedef.kind != "exception" or decl_id in self._orphaned:
                    continue
                if typedef.base is not None and typedef.base not in self._orphaned:
                    built.setdefault(typedef.base, []).append(decl_id)
            index = {parent: tuple(children) for parent, children in built.items()}
            self._exception_children = index
        return index

    def exception_children(self, decl_id: DeclId) -> tuple[DeclId, ...]:
        return self._exception_children_index().get(decl_id, ())

    def exception_nesting(self) -> ExceptionNesting:
        """Return the memoized depth-first numbering of the live exception hierarchy."""
        nesting = self._exception_nesting
        if nesting is None:
            children = self._exception_children_index()
            pre: dict[DeclId, int] = {}
            end: dict[DeclId, int] = {}
            depth: dict[DeclId, int] = {}
            for root_id, typedef in self._defs.items():
                if typedef.kind != "exception" or root_id in self._orphaned:
                    continue
                if typedef.base is not None and typedef.base not in self._orphaned:
                    continue
                pending = [(root_id, 0, False)]
                while pending:
                    node, level, leaving = pending.pop()
                    if leaving:
                        end[node] = len(pre)
                        continue
                    pre[node] = len(pre)
                    depth[node] = level
                    pending.append((node, level, True))
                    pending.extend(
                        (child, level + 1, False) for child in reversed(children.get(node, ()))
                    )
            nesting = ExceptionNesting(pre, end, depth)
            self._exception_nesting = nesting
        return nesting

    def is_builtin_exception_root(self, decl_id: DeclId) -> bool:
        """Whether *decl_id* is the built-in ``Exception``, reserved or loaded.

        It is the only exception without a base: an omitted ``extends`` means
        ``extends Exception``.
        """
        typedef = self._defs.get(decl_id)
        return typedef is not None and typedef.kind == "exception" and typedef.base is None

    def _invalidate_cache_for(self, decl_id: DeclId) -> None:
        self._record_fields_cache.pop(decl_id, None)
        self._enum_members_cache.pop(decl_id, None)
        self._enum_member_names_cache.pop(decl_id, None)
        self._enum_member_by_decl_cache.pop(decl_id, None)
        # Exception field accessors flatten inherited base chains, so changing
        # one exception can invalidate cached descendants as well as the changed
        # identity. Clear the exception caches wholesale rather than trying to
        # maintain a reverse-inheritance index.
        self._exception_field_links_cache.clear()
        self._exception_external_names_cache.clear()
        self._exception_fields_cache.clear()
        self._exception_field_kinds_cache.clear()
        self._exception_field_has_default_cache.clear()
        self._invalidate_table_analyses()

    def _forget_show_analyses(self) -> None:
        """Drop what depends on the declarations and on the ``Show`` instances."""
        self._show_analyses = {}
        self._show_closure = None

    def _invalidate_table_analyses(self) -> None:
        """Drop every whole-table result.

        Any declaration's flag or finiteness can depend on any other's, so one changed
        identity invalidates them all.
        """
        self._standard_builtins = None
        self._opaque_ids = None
        self._declaration_flags_cache = {}
        self._member_enum_owners = None
        self._finite_closure = None
        self._growth = None
        self._shape_builder = None
        self._relevant_params = None
        self._parse_structures.clear()
        self._instance_heads.clear()
        self._exception_children = None
        self._exception_nesting = None
        self._forget_show_analyses()

    def record_fields(self, handle: RecordType) -> Mapping[str, Type]:
        """Return *handle*'s field types with its ``type_args`` substituted in.

        Memoized per handle and its aliases: handles alike in both always map to
        the same substituted mapping object. The memo is bucketed by ``decl_id`` so a single
        identity's invalidation (:meth:`merge_from`) never has to scan entries
        for other identities.
        """
        decl_id = handle.decl_id
        key = self._cache_keys.exact_key(handle)
        bucket = self._record_fields_cache.get(decl_id)
        if bucket is not None:
            cached = bucket.get(key)
            if cached is not None:
                return cached
        typedef = self._defs[decl_id]
        subst = dict(zip(typedef.type_params, handle.type_args))
        result: Mapping[str, Type] = {
            fname: substitute(ftype, subst) for fname, ftype in typedef.fields
        }
        self._record_fields_cache.setdefault(decl_id, {})[key] = result
        return result

    def record_mutable_fields(self, handle: RecordType) -> frozenset[str]:
        """Return the names of *handle*'s ``var`` fields.

        Mutability is declared, so it is neither substituted into nor varied
        by a handle's ``type_args``: every handle for one declaration reads
        the same set straight off its ``TypeDef``, and there is nothing per
        handle to memoize (unlike :meth:`record_fields`).
        """
        return self._defs[handle.decl_id].mutable_fields

    def enum_members(self, handle: EnumType) -> tuple[RecordType, ...]:
        """Return *handle*'s member record types with ``type_args`` substituted in.

        Members retain their declaration identities and field ownership. The
        result is memoized per enum instantiation.
        """
        decl_id = handle.decl_id
        key = self._cache_keys.exact_key(handle)
        bucket = self._enum_members_cache.get(decl_id)
        if bucket is not None:
            cached = bucket.get(key)
            if cached is not None:
                return cached
        typedef = self._defs[decl_id]
        subst = dict(zip(typedef.type_params, handle.type_args))
        result = tuple(substitute(member, subst) for member in typedef.members)
        self._enum_members_cache.setdefault(decl_id, {})[key] = result
        return result

    def _member_enum_owner_index(self) -> Mapping[DeclId, tuple[DeclId, ...]]:
        """Return the memoized member-declaration -> owning-enum index.

        A member declared in one enum may also be referenced by others, so the
        relation is multi-valued and keeps registration order — the order the
        owner scan used before this index existed.
        """
        index = self._member_enum_owners
        if index is None:
            index = {}
            for enum_def in self._defs.values():
                if enum_def.kind != "enum":
                    continue
                for member in enum_def.members:
                    index[member.decl_id] = (
                        *index.get(member.decl_id, ()),
                        enum_def.decl_node_id,
                    )
            self._member_enum_owners = index
        return index

    def _enum_defs_owning_id(self, record_decl_id: DeclId) -> tuple[TypeDef, ...]:
        """Return the enum definitions naming *record_decl_id* a member, registration order."""
        owners = self._member_enum_owner_index().get(record_decl_id, ())
        return tuple(self._defs[owner_id] for owner_id in owners)

    def _enum_defs_owning(self, record: RecordType) -> tuple[TypeDef, ...]:
        """Return the enum definitions *record* is a member of, in registration order."""
        return self._enum_defs_owning_id(record.decl_id)

    @staticmethod
    def _match_enum_member_template(
        enum_def: TypeDef, member: RecordType, record: RecordType
    ) -> TypeTemplateMatch | None:
        """Match a concrete record against its own enum member's complete template.

        *member* is the enum's member of *record*'s declaration. An enum may have
        phantom parameters which no member record can reveal, so their missing
        bindings are permitted here. Callers that need a concrete enum handle still
        require bindings for every enum parameter.
        """
        return match_nominal_owner_template(TypeTemplate(member, enum_def.type_params), record)

    def _enum_membership_matches(
        self, owner_defs: tuple[TypeDef, ...], record: RecordType
    ) -> Iterator[tuple[TypeDef, TypeTemplateMatch]]:
        """Yield each of *owner_defs* paired with its member match for *record*.

        Skips an owner whose member template does not bind against *record*.
        """
        for typedef in owner_defs:
            member = next(item for item in typedef.members if item.decl_id == record.decl_id)
            match = self._match_enum_member_template(typedef, member, record)
            if match is not None:
                yield typedef, match

    def owning_enum_defs_for_selection(self, record_decl_id: DeclId) -> tuple[TypeDef, ...]:
        """Return the record identity's counted owning enum defs, registration order.

        Every *current* enum that declares or references the record; a
        superseded owning enum is skipped unless the record itself is
        superseded, so a retained member of a superseded enum keeps seeing
        that enum's methods.
        """
        record_def = self._defs.get(record_decl_id)
        record_is_current = record_def is not None and self.is_current(record_def)
        return tuple(
            enum_def
            for enum_def in self._enum_defs_owning_id(record_decl_id)
            if not (record_is_current and not self.is_current(enum_def))
        )

    def owning_enums_for_selection(
        self, record: RecordType
    ) -> tuple[tuple[TypeDef, Mapping[str, Type]], ...]:
        """Return *record*'s counted owning enums, with their partial bindings.

        See :meth:`owning_enum_defs_for_selection` for which enums count. A
        captured enum parameter's binding is present; a phantom (uncaptured)
        parameter is absent.
        """
        owner_defs = self.owning_enum_defs_for_selection(record.decl_id)
        return tuple(
            (enum_def, dict(match.bindings))
            for enum_def, match in self._enum_membership_matches(owner_defs, record)
        )

    def shared_enum(self, records: Sequence[RecordType]) -> EnumType | None:
        """Return the currently nameable enum instantiation *records*, at least one, all belong to.

        A member record captures only the enum parameters its fields use. The
        records therefore share an enum instantiation when they belong to the
        same current enum and their captured arguments give every shared
        parameter the same value; a parameter none of them captures may take
        any value, and is an unsolved variable in the result. Superseded enums remain
        available by identity for retained values, but their reused name cannot annotate
        a new expression. Of several such enums, the first in name path order is returned.
        """
        for enum_def in sorted(self._enum_defs_owning(records[0]), key=decl_def_sort_key):
            if not self.is_current(enum_def):
                continue
            members = {member.decl_id: member for member in enum_def.members}
            bindings: dict[str, Type] = {}
            for record in records:
                member = members.get(record.decl_id)
                if member is None:
                    break
                match = self._match_enum_member_template(enum_def, member, record)
                if match is None:
                    break
                for parameter, argument in match.bindings:
                    previous = bindings.setdefault(parameter, argument)
                    if previous != argument:
                        break
                else:
                    continue
                break
            else:
                return enum_def.enum_handle(
                    tuple(bindings.get(param, InferenceVarType()) for param in enum_def.type_params)
                )
        return None

    def record_matches_enum_member(
        self, enum: EnumType, type_params: tuple[str, ...], member_name: str, record: RecordType
    ) -> bool:
        """Return whether *record* is the inline member *member_name* of *enum* over *type_params*.

        This is what the owner-qualified spelling ``Enum::member_name`` selects.
        The owner's own *type_params* are inferred; every other owner argument
        must be convertible. A name mismatch is rejected directly, without
        consulting :meth:`inline_member`: this compares a matched pattern's
        declared member name against a checked subject's own record type,
        which may be an unrelated record sharing no member with *enum*.
        """
        if record.name != member_name:
            return False
        member = self.inline_member(enum, member_name)
        if member.decl_id != record.decl_id:
            return False
        match = match_nominal_owner_template(TypeTemplate(member, type_params), record)
        return match is not None and convertible(substitute(member, dict(match.bindings)), record)

    def is_enum_member(self, handle: RecordType) -> bool:
        """Return whether *handle* names a declaration registered as an enum member.

        This is a declaration-membership query: it remains true for a
        fieldless generic member whose record handle cannot reconstruct its
        owning enum's phantom arguments.
        """
        return handle.decl_id in self._member_enum_owner_index()

    def enum_member_names(self, handle: EnumType) -> Mapping[str, RecordType]:
        """Return the terminal member-name index for one enum instantiation."""
        decl_id = handle.decl_id
        key = self._cache_keys.exact_key(handle)
        bucket = self._enum_member_names_cache.get(decl_id)
        if bucket is not None:
            cached = bucket.get(key)
            if cached is not None:
                return cached
        result = {member.name: member for member in self.enum_members(handle)}
        self._enum_member_names_cache.setdefault(decl_id, {})[key] = result
        return result

    def enum_member_by_decl(self, handle: EnumType, decl_id: DeclId) -> RecordType | None:
        """Return *handle*'s member declared as *decl_id*, or ``None`` if it has none.

        The declaration-keyed counterpart of :meth:`enum_member_names`, memoized
        per enum instantiation the same way. Callers holding a constructor's
        declaration identity use this rather than rescanning the member tuple.
        """
        return self.enum_member_ids(handle).get(decl_id)

    def enum_member_ids(self, handle: EnumType) -> Mapping[DeclId, RecordType]:
        """Return *handle*'s members indexed by declaration id, memoized per instantiation.

        Membership tests and member lookups both key off a declaration id, so
        callers use this index rather than rescanning the member tuple.
        """
        enum_decl_id = handle.decl_id
        key = self._cache_keys.exact_key(handle)
        bucket = self._enum_member_by_decl_cache.get(enum_decl_id)
        if bucket is not None:
            cached = bucket.get(key)
            if cached is not None:
                return cached
        result = {member.decl_id: member for member in self.enum_members(handle)}
        self._enum_member_by_decl_cache.setdefault(enum_decl_id, {})[key] = result
        return result

    def shared_enum_members(self, source: EnumType, target: EnumType) -> tuple[RecordType, ...]:
        """Return *source* members that are also exact members of *target*.

        Constructor identity alone is insufficient for generic members: two
        instantiations of the same constructor are shared only when their
        captured type arguments also match. Source declaration order is
        preserved for deterministic lowering.
        """
        target_members = frozenset(self.enum_members(target))
        return tuple(member for member in self.enum_members(source) if member in target_members)

    def exception_fields(self, handle: ExceptionType) -> Mapping[str, Type]:
        """Return *handle*'s fully flattened field types (base chain applied).

        Exceptions are non-generic, so unlike :meth:`record_fields`/
        :meth:`enum_members` there is no ``type_args`` substitution — the
        result is memoized directly per ``decl_id``. Base fields come first
        (the root contributes ``message``), followed by the
        exception's own fields, matching declaration order.

        """
        return self._flatten_exception_fields(handle.decl_id)

    def _flatten_exception_fields(self, decl_id: DeclId) -> Mapping[str, Type]:
        return self._along_chain(
            decl_id,
            self._exception_fields_cache,
            dict,
            lambda fields, typedef: (
                {**fields, **dict(typedef.fields)} if typedef.fields else fields
            ),
        )

    def field_kinds(self, handle: RecordType | ExceptionType) -> tuple[tuple[str, ParamZone], ...]:
        """Return *handle*'s ``(field_name, ParamZone)`` pairs, in field order.

        For a record, reads the zones straight off its own ``TypeDef``
        (:attr:`TypeDef.field_kinds`) — declaration-level, like
        :meth:`record_mutable_fields`, so every instantiation of a generic
        record shares the same zones regardless of ``type_args`` and no
        memoization is needed. ``field_kinds`` has one entry per field, in
        order.

        For an exception, mirrors :meth:`exception_fields`'s base-chain
        flattening (base fields first, in declaration order, then the
        exception's own), memoized the same way — an exception's OWN fields
        honor their declared ``@arg-*`` attribute exactly like a record's
        fields do; only inheritance is exception-specific.
        """
        if isinstance(handle, ExceptionType):
            return self._flatten_exception_field_kinds(handle.decl_id)
        typedef = self._defs[handle.decl_id]
        return tuple(
            zip((fname for fname, _ftype in typedef.fields), typedef.field_kinds, strict=True)
        )

    def _flatten_exception_field_kinds(self, decl_id: DeclId) -> tuple[tuple[str, ParamZone], ...]:
        return self._along_chain(
            decl_id,
            self._exception_field_kinds_cache,
            tuple,
            lambda kinds, typedef: (
                (
                    *kinds,
                    *(
                        (fname, kind)
                        for (fname, _ftype), kind in zip(
                            typedef.fields, typedef.field_kinds, strict=True
                        )
                    ),
                )
                if typedef.fields
                else kinds
            ),
        )

    @staticmethod
    def _own_field_has_default(typedef: TypeDef) -> tuple[bool, ...]:
        """Return *typedef*'s own per-field default-presence tuple.

        Always a concrete tuple: :meth:`TypeDef.__post_init__` normalizes an
        omitted (``None``) construction argument into all-``False`` of
        ``fields``' length before any ``TypeDef`` instance is observable.
        """
        assert typedef.field_has_default is not None
        return typedef.field_has_default

    def field_has_default(self, handle: RecordType | ExceptionType) -> tuple[tuple[str, bool], ...]:
        """Return *handle*'s ``(field_name, has_default)`` pairs, in field order.

        Whether each field carries a declared default (see
        :attr:`TypeDef.field_has_default`) — the default EXPRESSION itself is
        not carried here; it reaches lowering the same route a function
        parameter default does (see :attr:`TypeDef.field_has_default`'s
        docstring). Mirrors :meth:`field_kinds` exactly: a record reads
        straight off its own ``TypeDef`` (declaration-level, so every
        instantiation of a generic record shares the same defaults); an
        exception flattens the ``extends`` base chain, base fields first, so
        an inherited field keeps its base's default presence.

        Consumes declarations already checked for acyclic inheritance.
        """
        if isinstance(handle, ExceptionType):
            return self._flatten_exception_field_has_default(handle.decl_id)
        typedef = self._defs[handle.decl_id]
        return tuple(
            zip(
                (fname for fname, _ftype in typedef.fields),
                self._own_field_has_default(typedef),
                strict=True,
            )
        )

    def _flatten_exception_field_has_default(self, decl_id: DeclId) -> tuple[tuple[str, bool], ...]:
        return self._along_chain(
            decl_id,
            self._exception_field_has_default_cache,
            tuple,
            lambda defaults, typedef: (
                (
                    *defaults,
                    *(
                        (fname, has_default)
                        for (fname, _ftype), has_default in zip(
                            typedef.fields, self._own_field_has_default(typedef), strict=True
                        )
                    ),
                )
                if typedef.fields
                else defaults
            ),
        )

    def field_external_names(
        self, handle: RecordType | ExceptionType
    ) -> Mapping[str, ExternalName]:
        """Return the renamed fields of *handle*, an exception's base chain applied.

        A field without ``@name``/``@json-name`` is absent from the mapping.
        """
        if isinstance(handle, RecordType):
            return dict(self._defs[handle.decl_id].field_external_names)
        return self._along_chain(
            handle.decl_id,
            self._exception_external_names_cache,
            dict,
            lambda names, typedef: (
                {**names, **dict(typedef.field_external_names)}
                if typedef.field_external_names
                else names
            ),
        )

    def external_name(self, handle: RecordType) -> ExternalName:
        """Return the ``@name``/``@json-name`` spellings of record *handle*'s declaration."""
        return self._defs[handle.decl_id].external_name

    def member_json_tag(self, member: RecordType, name: str) -> str:
        """An enum member's effective JSON ``$case`` tag (``@json-name`` ?? ``@name`` ?? *name*)."""
        return self.external_name(member).json(name)

    def declaration_doc(self, handle: RecordType | EnumType) -> str | None:
        """Return a record, member, or enum declaration's recognized ``@doc`` prose."""
        return self._defs[handle.decl_id].doc

    def field_docs(self, handle: RecordType) -> Mapping[str, str]:
        """Return the ``@doc`` prose of record *handle*'s documented fields."""
        return dict(self._defs[handle.decl_id].field_docs)

    def json_fields(self, handle: RecordType | ExceptionType) -> tuple[tuple[str, str, Type], ...]:
        """Return every field of *handle* as ``(declared_name, json_name, field_type)``.

        ``json_name`` is the effective JSON name (``@json-name`` ?? ``@name``
        ?? declared), covering every field — not only renamed ones, unlike
        :meth:`field_external_names`. An exception's base chain is flattened
        in, as for :meth:`exception_fields`.
        """
        renamed = self.field_external_names(handle)
        fields = (
            self.record_fields(handle)
            if isinstance(handle, RecordType)
            else self.exception_fields(handle)
        )
        return tuple(
            (name, renamed[name].json(name) if name in renamed else name, field_type)
            for name, field_type in fields.items()
        )

    def own_json_fields(self, handle: ExceptionType) -> tuple[tuple[str, str, Type], ...]:
        """Return the fields *handle* itself declares as :meth:`json_fields` entries.

        The base chain is not flattened in: a caller extending its base's
        flattened data by these entries does work proportional to the
        exception's own fields rather than its whole chain.
        """
        typedef = self._defs[handle.decl_id]
        renamed = dict(typedef.field_external_names)
        return tuple(
            (name, renamed.get(name, NO_EXTERNAL_NAME).json(name), field_type)
            for name, field_type in typedef.fields
        )

    def exception_def(self, handle: ExceptionType) -> TypeDef:
        """Return the registered ``TypeDef`` for *handle*.

        Used to read exception hierarchy metadata (``abstract``, ``base``),
        which lives here rather than on the ``ExceptionType`` handle.
        """
        return self._defs[handle.decl_id]

    def extend_exception_chain[T](
        self,
        typedef: TypeDef,
        *,
        built: Callable[[TypeDef], T | None],
        empty: T,
        extend: Callable[[T, TypeDef, tuple[tuple[str, str, Type], ...]], T],
        keep: Callable[[TypeDef, T], None],
    ) -> T:
        """Build *typedef*'s per-field data from its nearest base chain link already *built*.

        Walks the ``extends`` chain only up to that link (*empty* above the root), then
        calls ``extend(base, link, own)`` for each link below it, base first, and ``keep``
        with each result. *own* is the link's :meth:`own_json_fields`, which follow the
        inherited ones: no field redeclares an inherited one.
        """
        pending: list[TypeDef] = []
        cursor: TypeDef | None = typedef
        base = empty
        while cursor is not None:
            found = built(cursor)
            if found is not None:
                base = found
                break
            pending.append(cursor)
            cursor = None if cursor.base is None else self._defs[cursor.base]
        for link in reversed(pending):
            base = extend(base, link, self.own_json_fields(link.exception_handle()))
            keep(link, base)
        return base

    def entries(self) -> tuple[TypeDef, ...]:
        """Return all registered ``TypeDef``s (used for REPL and program table sharing)."""
        return tuple(self._defs.values())

    @property
    def defs(self) -> Mapping[DeclId, TypeDef]:
        """Every registered ``TypeDef``, keyed by its identity, as a read-only view.

        Includes every declaration the table has ever registered, superseded
        or not: a still-registered declaration's field/base references are
        handles naming a specific identity, and a reference to a superseded
        declaration must still resolve to that declaration's own shape.
        """
        return MappingProxyType(self._defs)

    def on_live_builtin(self, typ: Type) -> Type:
        """Re-point one builtin nominal at the declaration this program selects.

        :meth:`builtin_declaration` is the same selection the host mints from,
        so a nominal already naming it — and any type that names no builtin
        declaration at all — is returned unchanged.
        """
        if not isinstance(typ, (RecordType, EnumType, ExceptionType)):
            return typ
        live = self.builtin_declaration(typ.name)
        if live is None or live.decl_node_id == typ.decl_id:
            return typ
        handle = live.handle(() if isinstance(typ, ExceptionType) else typ.type_args)
        return with_aliases(handle, typ.aliases)

    def builtin_declaration(self, name: str) -> TypeDef | None:
        """Return the live registered ``builtin`` declaration named *name*, if any.

        Returns ``None`` for a program that declares no ``builtin`` of that
        name — the caller falls back to the seeded canonical shape, which is
        not itself a declaration.

        Builtin declarations are unique by complete scoped name, so a compile
        unit may contain several paths with this bare name. A live declaration
        outside the standard library overrides the standard declaration; within
        each tier the newest registered match wins. An orphaned declaration
        (:meth:`orphan`) is skipped because it never took effect.
        """
        standard: TypeDef | None = None
        override: TypeDef | None = None
        for decl_id, typedef in self._defs.items():
            if typedef.is_builtin and typedef.name == name and decl_id not in self._orphaned:
                if typedef.module_id.is_standard_library:
                    standard = typedef
                else:
                    override = typedef
        return override if override is not None else standard

    def contract_type(self, name: str) -> RecordType | EnumType | ExceptionType:
        """Return the type this program's own ``builtin`` declaration of *name* names.

        The single resolution of a host-contract built-in nominal (``ShellResult``,
        ``AgentRequest``, ``Agent``) shared by the checker and the lowerer: a
        program's own ``builtin record``/``builtin enum`` declaration of *name*
        -- at whatever scope path it is written -- when one is registered, else
        the seeded canonical (root) handle. A program loaded without the standard
        library declares no such ``builtin`` of its own for a name it does not
        itself define, so that case falls back to the seeded canonical handle,
        which is always registered. This is exactly the declaration the host's
        own minting table (``lower.lowerer.builtin_nominals_from_declarations``)
        is derived from, so a call's static type and the identity the host
        actually mints can never disagree.
        """
        declared = self.builtin_declaration(name)
        if declared is not None:
            return declared.handle()
        return BUILTIN_PRELUDE_TYPES[name]

    def standard_builtin_declaration(self, name: str) -> TypeDef | None:
        """Return the loaded standard-library source declaration for *name*.

        Host contracts may contain fields whose values are supplied by the
        standard host representation rather than by the selected top-level
        contract declaration. Reserved fallback identities cover the same
        fields when the owning standard-library module is not loaded.
        """
        return self.standard_builtin_declarations().get(name)

    def declare_standard_builtin_exception(self, handle: ExceptionType) -> None:
        """Publish a standard-library ``builtin exception``'s identity.

        Registering a shell establishes a declaration's identity one whole
        phase before its fields — and therefore its definition — can be
        resolved. An exception is never generic, so its handle *is* that
        identity in full, and a caller that needs nothing more
        (:meth:`exception_root`) can be answered from here while bodies are
        still resolving in any order. Definitions are unaffected: the
        ``TypeDef`` this names is registered later, as usual.
        """
        self._standard_builtin_exceptions[handle.name] = handle

    def exception_root(self) -> ExceptionType:
        """Return the built-in ``Exception``: loaded from the standard library, else reserved.

        Prefers the identity published for the declaration being compiled
        here, so an exception that omits ``extends`` names the same root
        whether or not the root's own body has been resolved yet. A program
        whose standard library was restored rather than read — its shells
        never ran here — answers from the registered declaration instead, and
        one loaded without a standard library falls back to the reserved
        identity.
        """
        published = self._standard_builtin_exceptions.get("Exception")
        if published is not None:
            return published
        standard = self.standard_builtin_declaration("Exception")
        return EXCEPTION_BASE if standard is None else standard.exception_handle()

    def option_handle(self, argument: Type, *, standard: bool = False) -> EnumType:
        """Return the ``Option[argument]`` handle this program's ``Option`` names.

        The default follows :meth:`builtin_declaration`, so a program's own
        ``builtin enum Option`` owns the values the language itself produces
        (an ``as?`` result). *standard* instead selects the loaded
        standard-library declaration, the identity an ``Option`` nested in a
        fixed host representation carries. Either way a program with no
        registered declaration — one loaded without the standard library —
        falls back to the seeded generic shape.
        """
        declaration = (
            self.standard_builtin_declaration("Option")
            if standard
            else self.builtin_declaration("Option")
        ) or OPTION_TYPE_DEF
        return declaration.enum_handle((argument,))

    def standard_builtin_declarations(self) -> Mapping[str, TypeDef]:
        """Return all loaded standard-library source builtin declarations."""
        result = self._standard_builtins
        if result is None:
            result = {}
            for decl_id, typedef in self._defs.items():
                if (
                    typedef.is_builtin
                    and typedef.module_id.is_standard_library
                    and decl_id not in self._orphaned
                ):
                    result[typedef.name] = typedef
            self._standard_builtins = result
        return result

    def builtin_declarations(self) -> Mapping[str, TypeDef]:
        """Return every bare name's currently live registered ``builtin`` declaration.

        The all-names counterpart of :meth:`builtin_declaration`: for each
        bare name, it applies the same non-standard-over-standard precedence,
        newest-within-tier tie-break, and orphan filtering. Building
        the host's minting table from this instead of an independent scan is
        how the host and the checker are kept from ever disagreeing about
        which declaration a built-in name denotes (see
        ``lower.lowerer.builtin_nominals_from_declarations``).
        """
        standard: dict[str, TypeDef] = {}
        overrides: dict[str, TypeDef] = {}
        for decl_id, typedef in self._defs.items():
            if typedef.is_builtin and decl_id not in self._orphaned:
                target = standard if typedef.module_id.is_standard_library else overrides
                target[typedef.name] = typedef
        return {**standard, **overrides}

    def opaque_declaration_ids(self) -> frozenset[DeclId]:
        """Return the identities of every ``@opaque`` record declaration."""
        cached = self._opaque_ids
        if cached is None:
            cached = frozenset(decl_id for decl_id, typedef in self._defs.items() if typedef.opaque)
            self._opaque_ids = cached
        return cached

    def nominal_satisfies(
        self,
        handle: RecordType | EnumType | ExceptionType,
        kind: BuiltinTrait,
        has_given: BuiltinGiven | None,
        *,
        allow_inference: bool = False,
    ) -> bool:
        """Return ``True`` if *handle* satisfies *kind* (cycle-safe; see :func:`satisfies`).

        *kind* maps onto its :class:`~agnette.agl.semantics.type_table.DataProperty`
        (:func:`_trait_data_property`); see
        :meth:`_nominal_satisfies_property` for the shared declaration-flag walk.
        """
        return self._verdict(
            (kind, has_given, allow_inference),
            handle,
            lambda: self._satisfies(handle, kind, has_given, allow_inference),
        )

    def _satisfies(
        self,
        handle: RecordType | EnumType | ExceptionType,
        kind: BuiltinTrait,
        has_given: BuiltinGiven | None,
        allow_inference: bool,
    ) -> bool:
        prop = _trait_data_property(kind)
        result = self._nominal_satisfies_property(
            handle,
            prop,
            lambda arg: satisfies(arg, kind, self, has_given, allow_inference=allow_inference),
            (lambda arg: _key_satisfies_hashable(arg, self, has_given, allow_inference))
            if LEAF_POLICIES[prop].dict_key_ok is not None
            else None,
        )
        # Only registered declarations can acquire later exception descendants.
        if (
            result
            and kind is BuiltinTrait.HASHABLE
            and not allow_inference
            and handle not in self._hashable_proofs
            and handle.decl_id in self._defs
            and not contains_type_var(handle)
            and not contains_inference_var(handle)
        ):
            self._hashable_proofs.add(handle)
        return result

    @property
    def hashable_proofs(self) -> frozenset[RecordType | EnumType | ExceptionType]:
        """Concrete nominal Hashable checks already relied on by checked code."""
        return frozenset(self._hashable_proofs)

    def nominal_is_json_convertible(self, handle: RecordType | EnumType | ExceptionType) -> bool:
        """Return ``True`` if *handle* has a JSON representation.

        A record and an exception convert to a JSON object of their fields, an
        enum to its member's tag (with the member's fields, if any has one), so
        the obstacles are a non-data leaf or a non-``Hashable``-keyed ``dict`` somewhere inside
        (:attr:`DataProperty.JSON_CONVERTIBLE`), checked structurally via
        :func:`is_json_convertible` rather than through :func:`satisfies`.
        """
        return self._verdict(
            DataProperty.JSON_CONVERTIBLE,
            handle,
            lambda: self._nominal_satisfies_property(
                handle,
                DataProperty.JSON_CONVERTIBLE,
                lambda arg: is_json_convertible(arg, self),
            ),
        )

    def nominal_is_extern_keyable(self, handle: RecordType | EnumType | ExceptionType) -> bool:
        """Return ``True`` if *handle* may cross an extern boundary (cycle-safe).

        Used by :func:`is_extern_keyable` for its nominal case; see
        :attr:`DataProperty.EXTERN_KEYABLE`.
        """
        return self._verdict(
            DataProperty.EXTERN_KEYABLE,
            handle,
            lambda: self._nominal_satisfies_property(
                handle,
                DataProperty.EXTERN_KEYABLE,
                lambda arg: is_extern_keyable(arg, self),
            ),
        )

    @contextmanager
    def shared_nominal_verdicts(self) -> Iterator[None]:
        """Within the block, a nominal handle's verdict is computed once per object.

        A handle's type arguments may share subterms so widely that walking them as a tree
        is exponential; the verdicts, keyed by the handle's identity, make each walk linear.
        The table must not change within the block.
        """
        outer = self._verdicts
        self._verdicts = {} if outer is None else outer
        try:
            yield
        finally:
            self._verdicts = outer

    def _verdict(
        self,
        variant: object,
        handle: RecordType | EnumType | ExceptionType,
        compute: Callable[[], bool],
    ) -> bool:
        """*compute*'s result, shared per *variant* and handle (:meth:`shared_nominal_verdicts`)."""
        memo = self._verdicts
        if memo is None:
            return compute()
        key = (variant, id(handle))
        hit = memo.get(key)
        if hit is None:
            # Retaining the handle keeps its ``id`` unique while the entry lives.
            hit = memo[key] = (handle, compute())
        return hit[1]

    def _nominal_satisfies_property(
        self,
        handle: RecordType | EnumType | ExceptionType,
        prop: DataProperty,
        structural: Callable[[Type], bool],
        key_ok: Callable[[Type], bool] | None = None,
    ) -> bool:
        """Shared declaration-flag + relevant-type-argument walk for one *prop*.

        Declaration-level: *handle*'s declaration must not be flagged
        (:meth:`declaration_flags`, one fixpoint per *prop*, checked first
        so a flag applying by declaration identity alone — e.g. host-minted
        origin — still applies before any ``TypeDef`` is registered), and,
        when registered, each concrete ``type_args`` entry at a relevant
        parameter position must itself satisfy *prop*, via *structural*; an
        exception carries no ``type_args``, so only its declaration flag
        applies.

        For a policy with ``dict_key_ok`` set, the argument at a KEY parameter position
        (``DeclarationFlags.key_params`` — e.g. ``Box[K]`` with field
        ``d: dict[K, int]``) must ADDITIONALLY satisfy that policy's own
        ``dict_key_ok`` check directly (by *key_ok* when given, to consult local
        givens). A key parameter is deferred in its declaration's template, so
        this check happens at the concrete reference.
        """
        policy = LEAF_POLICIES[prop]
        if isinstance(handle, ExceptionType) and policy.exceptions_bad:
            return False
        flags = self.declaration_flags(prop)
        if handle.decl_id in flags.flagged:
            return False
        if isinstance(handle, ExceptionType):
            return True
        typedef = self._defs[handle.decl_id]
        relevant = self.relevant_params_by_decl()[handle.decl_id]
        if not all(
            structural(arg)
            for pname, arg in zip(typedef.type_params, handle.type_args)
            if pname in relevant
        ):
            return False
        dict_key_ok = policy.dict_key_ok
        if dict_key_ok is None:
            return True
        key_params = flags.key_params[handle.decl_id]
        return all(
            key_ok(arg) if key_ok is not None else dict_key_ok(arg, self, frozenset())
            for pname, arg in zip(typedef.type_params, handle.type_args)
            if pname in key_params
        )

    def declaration_flags(self, prop: DataProperty) -> "DeclarationFlags":
        """Return the cached whole-table fixpoint for *prop*."""
        cached = self._declaration_flags_cache.get(prop)
        if cached is None:
            from agnette.agl.semantics.analyses import compute_declaration_flags

            cached = compute_declaration_flags(self, LEAF_POLICIES[prop])
            self._declaration_flags_cache[prop] = cached
        return cached

    def has_finite_schema(self, t: Type) -> bool:
        """Return ``True`` if every declaration reachable from *t* has a finite closure.

        Thin wrapper over :meth:`first_infinite_declaration`: *t* has a
        finite schema iff no infinite declaration is reachable from it.
        """
        return self.first_infinite_declaration(t) is None

    def first_infinite_declaration(self, t: Type) -> TypeDef | None:
        """Return the first infinite declaration reachable from *t*, or ``None``.

        Walks *t*'s own (finite) type tree for nominal references
        (:func:`~agnette.agl.semantics.analyses.nominal_references`), then
        extends to every transitively reachable declaration via the
        (declaration-level, argument-independent) reference graph, breadth-
        first, checking each one's finite-closure flag. Never expands a
        concrete instantiation, so it terminates regardless of how *t*'s
        declarations recurse. Breadth-first (rather than depth-first) and
        ordered deterministically (*t*'s own nominal references in tree
        order, then each further hop sorted by declaration name — never by
        identity, so the reported "culprit" never depends on declaration
        numbering) so that, when *t* itself names an infinite declaration,
        that declaration — the most useful "culprit" for a use-site
        diagnostic — is reported before any declaration reachable only
        through a nested field.
        """
        from agnette.agl.semantics.analyses import nominal_references_for_schema

        caps = self._finite_closure_result()
        relevant_params = self.relevant_params_by_decl()
        result_id = bfs_first(
            (ref.decl_id for ref in nominal_references_for_schema(t, self._defs, relevant_params)),
            lambda decl_id: caps.successors[decl_id],
            lambda decl_id: decl_id if decl_id in caps.infinite else None,
            key=self._decl_id_sort_key,
        )
        return None if result_id is None else self._defs[result_id]

    def reaches_infinite(self, decl_id: DeclId) -> bool:
        """Whether *decl_id* is, or reaches, a declaration without a finite closure."""
        return decl_id in self._finite_closure_result().reaching_infinite

    def on_growing_cycle(self, outer: Type, component: Type) -> bool:
        """Whether *component* mentions a type of the growing cycle that *outer* lies on."""
        if not isinstance(outer, (RecordType, EnumType)):
            return False
        growth = self._growth_result()
        if (cycle := growth.get(outer.decl_id)) is None:
            return False
        return any(
            isinstance(node, (RecordType, EnumType))
            and (found := growth.get(node.decl_id)) is not None
            and found.cycle == cycle.cycle
            for node in iter_distinct_types(component)
        )

    def canonical_arguments(self, typ: Type) -> Type:
        """Return *typ* with each argument taking unboundedly many types made canonical.

        A cycle nesting itself at ever larger arguments grows them only where no schema
        depends on them, or in their aliases. Those parts are erased, so the types that the
        fields of canonical types reach are finitely many. Making arguments canonical never
        changes which instance applies: only aliases that the cycle writes in them are
        dropped, and :class:`DependsOnGrown` is raised where an instance that may match within
        *typ* is written through a dropped alias, or through an alias of a part within which
        anything is erased or dropped.
        """
        if not isinstance(typ, (RecordType, EnumType)):
            return typ
        if (growth := self._growth_result().get(typ.decl_id)) is None:
            return typ
        params = self._defs[typ.decl_id].type_params
        relevant = self.relevant_params_by_decl()

        # The results within which something is erased or dropped, by identity.
        changed: dict[int, Type] = {id(GROWN): GROWN}

        def canonical(node: Type) -> Type:
            through = {ref.decl_id for ref in node.aliases}
            if isinstance(node, (RecordType, EnumType)) and node.decl_id in growth.nominals:
                kept = relevant[node.decl_id]
                declared = self._defs[node.decl_id].type_params
                args = tuple(
                    arg if name in kept else GROWN for name, arg in zip(declared, node.type_args)
                )
                node = replace(node, type_args=args)
            if not through.isdisjoint(growth.aliases):
                kept_aliases = tuple(
                    ref
                    for ref in node.aliases
                    if ref.decl_id not in growth.aliases and ref != _DROPPED_ALIAS
                )
                # Outermost, where matching an instance head expands it away.
                node = with_aliases(node, (_DROPPED_ALIAS, *kept_aliases))
            parts = chain(type_children(node), *(ref.type_args for ref in node.aliases))
            below = any(id(part) in changed for part in parts)
            # Dropping an alias of a node leaves what its other aliases match unchanged.
            affected = (
                through if below or _GROWN_ALIAS in node.aliases else through & growth.aliases
            )
            if affected and (instance := self._instance_written_as(affected, typ)) is not None:
                raise DependsOnGrown(instance)
            if below or any(ref in _MARKERS for ref in node.aliases):
                changed[id(node)] = node
            return node

        args = tuple(
            arg
            if name not in growth.params
            else transform_type(arg, canonical)
            if name in relevant[typ.decl_id]
            else GROWN
            for name, arg in zip(params, typ.type_args)
        )
        return replace(typ, aliases=(), type_args=args)

    def _instance_written_as(self, aliases: Collection[int], within: Type) -> InstanceDef | None:
        """Return an instance of ``Parse`` or ``Show`` whose head is written through one of
        the alias declarations *aliases*, anywhere within it, and may match within *within*.
        """
        written = (
            instance
            for kind in (BuiltinTrait.PARSE, BuiltinTrait.SHOW)
            for instance in self.instances_of(RESERVED_TRAIT_IDS[kind])
            if any(
                ref.decl_id in aliases
                for node in iter_distinct_types(instance.head.type_args[0], alias_args=True)
                for ref in node.aliases
            )
        )
        if (first := next(written, None)) is None:
            return None
        reached = self._constructors_within(within)
        return next(
            (
                instance
                for instance in chain((first,), written)
                if _head_constructor(instance.head.type_args[0]) in reached
            ),
            None,
        )

    def _constructors_within(self, typ: Type) -> set[object]:
        """The constructors of the types that *typ* and the fields of the declarations it
        reaches are made of, and that of type variables.
        """
        from agnette.agl.semantics.analyses import field_templates

        found: set[object] = {TypeVarType}
        entered: set[DeclId] = set()
        pending = [typ]
        while pending:
            for node in iter_distinct_types(pending.pop(), alias_args=True):
                found.add(_head_constructor(node))
                if isinstance(node, (RecordType, EnumType)) and node.decl_id not in entered:
                    entered.add(node.decl_id)
                    templates = field_templates(self._defs[node.decl_id], self._defs)
                    pending.extend(template for _, template in templates)
        return found

    def _growth_result(self) -> "Mapping[DeclId, Growth]":
        if self._growth is None:
            from agnette.agl.semantics.analyses import compute_growth

            self._growth = compute_growth(self)
        return self._growth

    def shape_builder(self) -> "ShapeBuilder":
        """Return the builder of this table's current declaration shapes."""
        if self._shape_builder is None:
            from agnette.agl.semantics.shapes import ShapeBuilder

            self._shape_builder = ShapeBuilder(self)
        return self._shape_builder

    def canonical_schema_type(self, t: Type) -> Type:
        """Return *t* with schema-irrelevant nominal type arguments canonicalized.

        Phantom parameters cannot affect a declaration's emitted JSON schema,
        so schema planning must treat instantiations that differ only at those
        positions as the same node. Relevant arguments are canonicalized
        recursively so phantom differences nested inside them are erased too.
        """
        return self._canonical_schema_type(t, self.relevant_params_by_decl(), {})

    def schema_relevant_params(self, decl_id: DeclId) -> frozenset[str]:
        """Return the subset of *decl_id*'s own type parameters that affect its schema.

        A phantom parameter (absent from this set) never reaches a field or
        variant position, directly or through another declaration's own
        relevant parameter, so it cannot affect *decl_id*'s emitted JSON shape;
        an encode-plan template only takes one parameter per relevant name (see
        ``type_schema.build_encode_plan``'s growing-template builder).
        """
        return self.relevant_params_by_decl()[decl_id]

    def _canonical_schema_type(
        self, t: Type, relevant_params: Mapping[DeclId, frozenset[str]], memo: dict[int, Type]
    ) -> Type:
        result = memo.get(id(t))
        if result is None:
            result = memo[id(t)] = self._canonicalize(t, relevant_params, memo)
        return result

    def _canonicalize(
        self, t: Type, relevant_params: Mapping[DeclId, frozenset[str]], memo: dict[int, Type]
    ) -> Type:
        match t:
            case RecordType():
                return RecordType(
                    name=t.name,
                    type_args=self._canonical_schema_args(t, relevant_params, memo),
                    module_id=t.module_id,
                    scope_path=t.scope_path,
                    decl_id=t.decl_id,
                )
            case EnumType():
                return EnumType(
                    name=t.name,
                    type_args=self._canonical_schema_args(t, relevant_params, memo),
                    module_id=t.module_id,
                    scope_path=t.scope_path,
                    decl_id=t.decl_id,
                )
            case ArrayType(elem=elem):
                return ArrayType(self._canonical_schema_type(elem, relevant_params, memo))
            case DictType(key=key, value=value):
                return DictType(
                    self._canonical_schema_type(key, relevant_params, memo),
                    self._canonical_schema_type(value, relevant_params, memo),
                )
            case FunctionType(params=params, result=result):
                return FunctionType(
                    params=tuple(
                        self._canonical_schema_type(p, relevant_params, memo) for p in params
                    ),
                    result=self._canonical_schema_type(result, relevant_params, memo),
                )
            case (
                ExceptionType()
                | TraitType()
                | UnitType()
                | TextType()
                | JsonType()
                | BoolType()
                | IntType()
                | DecimalType()
                | BottomType()
                | TypeVarType()
                | InferenceVarType()
            ):
                return t
            case _ as unreachable:  # pragma: no cover
                assert_never(unreachable)

    def _canonical_schema_args(
        self,
        t: RecordType | EnumType,
        relevant_params: Mapping[DeclId, frozenset[str]],
        memo: dict[int, Type],
    ) -> tuple[Type, ...]:
        typedef = self._defs[t.decl_id]
        relevant = relevant_params[t.decl_id]
        return tuple(
            self._canonical_schema_type(arg, relevant_params, memo)
            if pname in relevant
            else UnitType()
            for pname, arg in zip(typedef.type_params, t.type_args)
        )

    def no_finite_schema_reason(self, t: Type) -> str | None:
        """Return why *t* has no finite JSON schema, as a diagnostic clause.

        ``None`` when *t* has one (:meth:`has_finite_schema`). Names the declaration at
        fault, which may be *t*'s own or one it reaches through a field.
        """
        culprit = self.first_infinite_declaration(t)
        if culprit is None:
            return None
        return (
            f"'{qualified_decl_name(culprit)}' contains itself at ever larger type arguments, "
            f"so '{t!r}' has no finite JSON schema"
        )

    def json_representation_obstacle(self, t: Type) -> str | None:
        """Return why *t* has no JSON representation, as a diagnostic clause.

        Thin formatter over the culprit search of :meth:`representation_culprit`, with every
        type variable standing for data, as the cast to ``json`` takes it: ``None``
        when *t* converts, otherwise its structural culprit rendered into a
        clause for a caller to splice into its own sentence. Names the innermost
        declaration field only; the rest of the culprit's path is for
        :class:`~agnette.agl.semantics.wire.WireObstacle`.
        """
        culprit = self._culprit(
            t, DataProperty.JSON_CONVERTIBLE, no_builtin_given, vars_are_data=True
        )
        if culprit is None:
            return None
        # Only ``Hashable`` flags a ``var`` field.
        assert not isinstance(culprit, MutableField)
        match culprit:
            case NonDataLeaf(leaf=leaf):
                return f"'{spell_bounded(leaf)}' has no JSON representation"
            case NonDataField(typedef=typedef, field_name=field_name, field_type=field_type):
                return (
                    f"field '{field_name}' of '{qualified_decl_name(typedef)}' has type "
                    f"'{spell_bounded(field_type)}', which has no JSON representation"
                )
            case BadDictKey(key_type=key_type):
                return f"'{spell_bounded(key_type)}' is not Hashable, so it cannot be a dict key"
            case BadDictKeyField(typedef=typedef, field_name=field_name, key_type=key_type):
                return (
                    f"field '{field_name}' of '{qualified_decl_name(typedef)}' has a dict key "
                    f"of type '{spell_bounded(key_type)}', which is not Hashable"
                )
            case BadKeyArgument(
                source=source,
                field_name=field_name,
                target=target,
                param_name=param_name,
                argument=argument,
            ):
                supplier = (
                    f"field '{field_name}' of '{qualified_decl_name(source)}'"
                    if source is not None and field_name is not None
                    else "the type"
                )
                return (
                    f"{supplier} supplies '{spell_bounded(argument)}' for the key parameter "
                    f"'{param_name}' of '{qualified_decl_name(target)}', which is not Hashable"
                )
            case _ as unreachable:  # pragma: no cover
                assert_never(unreachable)

    def representation_culprit(
        self,
        t: Type,
        prop: DataProperty = DataProperty.JSON_CONVERTIBLE,
        has_given: BuiltinGiven = no_builtin_given,
    ) -> JsonRepresentationCulprit | None:
        """Return why *t* lacks *prop*, as a structural culprit.

        *prop* is ``JSON_CONVERTIBLE`` (:func:`is_json_convertible`) or ``DECODABLE``
        (:func:`satisfies` under *has_given*, which also demands every type variable
        *t* mentions be ``Decodable``); the search follows *prop*'s :class:`LeafPolicy`.
        ``None`` when *t* has it, or when nothing more specific than "this type does not
        convert" can be said — an unresolved inference variable under JSON, say, whose real
        problem is inference rather than representation.

        Otherwise one tagged culprit, tried in this order: (1) a bad leaf, or a dict key that
        is not ``Hashable``, reached through *t*'s own structure; (2) the same inside a
        declaration, found breadth-first from *t*'s nominal references through the fields
        that carry failing references, so the shallowest declaration is named, each field
        read as instantiated by the references leading to it; (3) a type variable *t* mentions
        that lacks *prop*. A culprit inside a declaration carries the ``(field, owner)`` path
        that reaches it. :meth:`json_representation_obstacle` formats the result.
        """
        culprit = self._culprit(t, prop, has_given)
        # Only ``Hashable`` flags a ``var`` field.
        assert not isinstance(culprit, MutableField)
        return culprit

    def trait_culprit(
        self, t: Type, kind: BuiltinTrait, has_given: BuiltinGiven
    ) -> TraitCulprit | None:
        """Return why *t* lacks the builtin trait *kind* under *has_given*.

        :meth:`representation_culprit` under *kind*'s :class:`LeafPolicy`: for ``Hashable``,
        a ``var`` field is a culprit too, and an ``array`` or ``dict`` is itself the bad leaf.
        """
        return self._culprit(t, _trait_data_property(kind), has_given)

    def _culprit(
        self,
        t: Type,
        prop: DataProperty,
        has_given: BuiltinGiven,
        *,
        vars_are_data: bool = False,
    ) -> TraitCulprit | None:
        with self.shared_nominal_verdicts():
            search = _CulpritSearch(self, prop, has_given, t, vars_are_data)
            return None if search.holds(t) else search.culprit(t)

    def _decl_id_sort_key(self, decl_id: DeclId) -> tuple[tuple[str, ...], tuple[str, ...], str]:
        """Resolve *decl_id* against this table for :func:`decl_id_sort_key`."""
        return decl_id_sort_key(self._defs, decl_id)

    def relevant_params_by_decl(self) -> Mapping[DeclId, frozenset[str]]:
        """Return each declaration's own type parameters that can reach a field.

        Phantom parameters are absent.
        """
        if self._relevant_params is None:
            from agnette.agl.semantics.analyses import compute_relevant_params

            self._relevant_params = {
                decl_id: frozenset(params)
                for decl_id, params in compute_relevant_params(
                    self._defs, through_containers=True
                ).items()
            }
        return self._relevant_params

    def _finite_closure_result(self) -> "FiniteClosure":
        if self._finite_closure is None:
            from agnette.agl.semantics.analyses import compute_finite_closure

            self._finite_closure = compute_finite_closure(self)
        return self._finite_closure

    def merge_from(self, other: "TypeTable") -> None:
        """Copy every entry and name-index mapping from *other* into this table.

        Used to carry accumulated declarations across REPL entries (and to
        seed a fresh per-entry environment from the session's persisted
        state). *other* is treated as authoritative: a def already present
        under the same identity is overwritten, and *other*'s name index
        entries overwrite this table's own — mirroring the last-write-wins
        semantics already used to seed the embedded type dict (``_types``).
        Callers that seed the SAME live table from the SAME source more than
        once within one check (see
        :meth:`~agnette.agl.typecheck.env.TypeEnvironment.seed_from`'s
        ``merge_type_table``) must skip a second, now-stale call instead of
        relying on this method to detect it — a later declaration under a
        name path this table already binds to a different identity is
        expected to take the name over unconditionally, so there is no
        general way to tell that apart from a stale re-seed here.

        Skips the write (and the resulting cache invalidation) entirely when
        the incoming def is identical to the one already registered under
        that identity, since no cached substitution can be stale in that case.
        """
        for decl_id, typedef in other._defs.items():
            if self._defs.get(decl_id) == typedef:
                continue
            if decl_id not in self._defs:
                self._type_generations.setdefault(typedef.declaration_key, []).append(decl_id)
            self._defs[decl_id] = typedef
            self._note_inline_member_record(typedef)
            self._forget_methods_of(decl_id)
            self._invalidate_cache_for(decl_id)
        for name_key, decl_id in other._name_index.items():
            self._claim_name(self._name_index, name_key, decl_id)
        for trait_id, trait in other._traits.items():
            if trait_id not in self._traits:
                self._trait_generations.setdefault(trait.declaration_key, []).append(trait_id)
        declarations = {**self._builtin_declarations, **other._builtin_declarations}
        self._traits.update(other._traits)
        for name_key, decl_id in other._trait_name_index.items():
            self._claim_name(self._trait_name_index, name_key, decl_id)
        for alias in other._aliases.values():
            self._store_alias(alias)
        for name_key, decl_id in other._alias_name_index.items():
            self._claim_name(self._alias_name_index, name_key, decl_id)
        for name, trait_ids in other._trait_methods_by_name.items():
            self._trait_methods_by_name.setdefault(name, set()).update(trait_ids)
        self._trait_bindings.update(other._trait_bindings)
        for binding in declarations.values():
            self._install_builtin_trait(binding)
        for trait_id, found in other._instances.items():
            self._instances.setdefault(trait_id, {}).update(found)
        self._parse_structures.clear()
        self._instance_heads.clear()
        self._instances_by_decl.update(other._instances_by_decl)
        self._forget_show_analyses()
        self._replaced_instances.update(other._replaced_instances)
        for enum_id, members in other._inline_members.items():
            self._inline_members.setdefault(enum_id, {}).update(members)
        # Orphan status travels with the declaration: a session seeds a fresh
        # table from its accumulated one on every entry, so a declaration
        # orphaned once must stay orphaned for the rest of the session.
        self._orphaned |= other._orphaned
        self._hashable_proofs.update(other._hashable_proofs)
        for decl_id, methods in other._methods.items():
            for candidates in methods.values():
                for method in candidates.values():
                    self._put_method(decl_id, method)
        for constructor, methods in other._builtin_methods.items():
            for candidates in methods.values():
                for method in candidates.values():
                    self.register_builtin_method(constructor, method)


def decl_def_sort_key(typedef: TypeDef | TraitDef) -> tuple[tuple[str, ...], tuple[str, ...], str]:
    """Deterministic sort key for a ``TypeDef`` (module, scope path, then name).

    Name-based, never identity-based, so a "first"/"culprit" declaration
    chosen by sorting a set of ``TypeDef``s never depends on declaration
    numbering (AST node id order).
    """
    return (typedef.module_id.segments, typedef.scope_path, typedef.name)


def decl_id_sort_key(
    defs: Mapping[DeclId, TypeDef], decl_id: DeclId
) -> tuple[tuple[str, ...], tuple[str, ...], str]:
    """Deterministic sort key for registered *decl_id*, resolved to its declaration in *defs*.

    Every SCC/BFS traversal that has to order declaration identities sorts by
    declaration name (:func:`decl_def_sort_key`) rather than by identity, so a
    "first"/"culprit" declaration chosen from a fixpoint never depends on
    declaration numbering.
    """
    return decl_def_sort_key(defs[decl_id])


def qualified_decl_name(typedef: TypeDef | TraitDef) -> str:
    """Return *typedef*'s user-facing name, module-qualified where a reader needs it.

    The spelling of its handles (:func:`~agnette.agl.semantics.types.spell_nominal`).
    """
    return spell_nominal(typedef.module_id, typedef.scope_path, typedef.name, typedef.decl_node_id)


type _Nominal = RecordType | EnumType | ExceptionType


def _type_args(ref: _Nominal) -> tuple[Type, ...]:
    """The type arguments of *ref*; an exception has none."""
    return () if isinstance(ref, ExceptionType) else ref.type_args


@dataclass(frozen=True, slots=True)
class _Found:
    """What a structural walk names: a bad leaf, or a dict key that is not ``Hashable``."""

    typ: Type
    is_key: bool


@dataclass(frozen=True, slots=True)
class _Visit:
    """A declaration reference the culprit search reached.

    *identity* is what the search deduplicates on: the declaration for a reference its
    parent's field names literally at arguments that grow without end (revisiting such a
    recursion adds nothing), else the reference itself. *ref* is the owner,
    schema-canonical and interned. *via* is the field of *parent*'s owner that carries it
    (``None`` for a seed or an exception's base or descendant).
    """

    identity: InternedTypeId | DeclId
    ref: _Nominal = field(compare=False)
    parent: _Visit | None = field(default=None, compare=False)
    via: str | None = field(default=None, compare=False)


@dataclass(frozen=True, slots=True)
class _OwnerField:
    """A field of a reference: its declared type, that type as the reference instantiates it,
    and the references the declared type names literally, as instantiated."""

    name: str
    declared: Type
    instance: Type
    literals: frozenset[InternedTypeId]


class _CulpritSearch:
    """One culprit search over *table* for *prop* (see :meth:`TypeTable.representation_culprit`).

    The decision, the deferral rule and the leaves that count as bad all derive from *prop*'s
    :class:`LeafPolicy` and the oracle.
    """

    def __init__(
        self,
        table: TypeTable,
        prop: DataProperty,
        oracle: BuiltinGiven,
        t: Type,
        vars_are_data: bool,
    ) -> None:
        self.vars_are_data = vars_are_data
        self.table = table
        self.prop = prop
        self.policy = LEAF_POLICIES[prop]
        assert self.policy.decide is not None
        self.decide = self.policy.decide
        self.oracle = oracle
        self.free = free_type_vars(t)
        # A type variable at a key position is judged by what it may stand for, so it is
        # deferred to the leaf search below rather than named a bad key.
        self.deferred = frozenset(
            name
            for name in self.free
            if self.policy.var_trait is None or oracle(TypeVarType(name), BuiltinTrait.HASHABLE)
        )
        # Every reference is interned: the search hashes and compares only their identities.
        self.pool = TypePool()
        self._fields: dict[InternedTypeId, dict[str, _OwnerField]] = {}

    def var_ok(self, name: str) -> bool:
        trait = self.policy.var_trait
        if trait is None:
            return self.vars_are_data
        return self.oracle(TypeVarType(name), trait)

    def holds(self, t: Type) -> bool:
        return self.decide(t, self.table, self.oracle)

    def leaf_is_bad(self, t: Type) -> bool:
        match t:
            case UnitType() | FunctionType():
                return self.policy.non_data_bad
            case TypeVarType(name=name):
                return not self.var_ok(name)
            case TraitType() | BottomType() | InferenceVarType():
                return self.policy.names_open_leaves
            case ExceptionType():
                return self.policy.exceptions_bad
            case RecordType():
                return self.policy.non_data_bad and t.decl_id in self.table.opaque_declaration_ids()
            case _:
                return False

    def key_ok(self, key: Type, deferred: frozenset[str] | None = None) -> bool:
        """Check a dict key; a *deferred* override probes a template without local givens."""
        check = self.policy.dict_key_ok
        return (
            check is None
            or (
                deferred is None
                and self.policy.var_trait is not None
                and self.oracle(key, BuiltinTrait.HASHABLE)
            )
            or check(key, self.table, self.deferred if deferred is None else deferred)
        )

    def structural(self, t: Type, deferred: frozenset[str] | None = None) -> _Found | None:
        """The first bad leaf or bad dict key in *t*'s own structure; a dict key is named
        before anything inside it. Stops at a nominal, whose fields the declaration search reads.
        *deferred* overrides the type variables a key may stand for.
        """
        match t:
            case ArrayType() | DictType() if not self.policy.recurse_containers:
                return _Found(t, False)
            case ArrayType(elem=elem):
                return self.structural(elem, deferred)
            case DictType(key=key, value=value):
                if not self.key_ok(key, deferred):
                    return _Found(key, True)
                return self.structural(key, deferred) or self.structural(value, deferred)
            case _:
                return _Found(t, False) if self.leaf_is_bad(t) else None

    def culprit(self, t: Type) -> TraitCulprit | None:
        found = self.structural(t)
        if found is not None:
            return BadDictKey(found.typ) if found.is_key else NonDataLeaf(found.typ)
        seeds = [self.visit(self.owner(ref)) for ref in self.failing_references(t)]
        # mypy joins the culprit union's members to ``object`` when solving ``bfs_first``.
        blamed = cast(
            TraitCulprit | None,
            bfs_first(seeds, self.successors, self.blame, key=self.order),
        )
        return blamed or next(
            (NonDataLeaf(TypeVarType(name)) for name in sorted(self.free) if not self.var_ok(name)),
            None,
        )

    def visit(
        self,
        ref: _Nominal,
        parent: _Visit | None = None,
        via: str | None = None,
        literal: bool = False,
    ) -> _Visit:
        interned = cast(_Nominal, self.pool.intern(ref))
        growing = literal and any(
            self.table.reaches_infinite(part.decl_id)
            for part in iter_distinct_types(interned)
            if isinstance(part, (RecordType, EnumType, ExceptionType))
        )
        return _Visit(
            interned.decl_id if growing else self.pool.identity(interned), interned, parent, via
        )

    def blame(self, visit: _Visit) -> TraitCulprit | None:
        """The culprit in the fields of *visit*, if its own structure holds one."""
        for owned in self.fields(visit.ref).values():
            declaring = self.declaring_var(visit.ref, owned.name)
            if declaring is not None:
                return MutableField(declaring, owned.name, self.path(visit))
            found = self.structural(owned.instance)
            if found is not None:
                return self.at_field(visit, owned, found)
        return None

    def declaring_var(self, ref: _Nominal, name: str) -> TypeDef | None:
        """The declaration of *ref*'s field *name* when it is a ``var`` field the policy flags."""
        if not self.policy.var_fields_bad:
            return None
        typedef = self.table.typedef_of(ref.decl_id)
        members = [self.table.typedef_of(member.decl_id) for member in typedef.members]
        return next((owner for owner in [typedef, *members] if name in owner.mutable_fields), None)

    def order(self, visit: _Visit) -> tuple[tuple[str, ...], tuple[str, ...], str]:
        return self.table._decl_id_sort_key(visit.ref.decl_id)

    def failing_references(self, t: Type) -> Iterator[_Nominal]:
        """The nominal references of *t* outside any other's arguments that lack *prop*."""
        if isinstance(t, (RecordType, EnumType, ExceptionType)):
            if not self.holds(t):
                yield t
            return
        for child in type_children(t):
            yield from self.failing_references(child)

    def owner(self, ref: _Nominal) -> _Nominal:
        """*ref* without the arguments a wire form never carries, interned."""
        canonical = self.table.canonical_schema_type(self.pool.intern(ref))
        # Canonicalizing keeps a nominal reference nominal.
        return cast(_Nominal, self.pool.intern(canonical))

    def fields(self, ref: _Nominal) -> dict[str, _OwnerField]:
        """The fields of *ref* by name, each read as *ref* instantiates it."""
        cached = self._fields.get(self.pool.identity(ref))
        if cached is not None:
            return cached
        from agnette.agl.semantics.analyses import field_templates, nominal_references

        typedef = self.table.typedef_of(ref.decl_id)
        arguments = dict(zip(typedef.type_params, _type_args(ref)))
        owned = {
            name: _OwnerField(
                name,
                declared,
                substitute(declared, arguments),
                frozenset(
                    self.pool.identity(self.owner(cast(_Nominal, substitute(named, arguments))))
                    for named in nominal_references(declared)
                ),
            )
            for name, declared in field_templates(typedef, self.table.defs)
        }
        self._fields[self.pool.identity(ref)] = owned
        return owned

    def successors(self, visit: _Visit) -> Iterator[_Visit]:
        """The failing references in the fields of *visit*, then an exception's flagged kin."""
        for owned in self.fields(visit.ref).values():
            for ref in self.failing_references(owned.instance):
                owner = self.owner(ref)
                literal = self.pool.identity(owner) in owned.literals
                yield self.visit(owner, visit, owned.name, literal)
        typedef = self.table.typedef_of(visit.ref.decl_id)
        if typedef.kind == "exception":
            flagged = self.table.declaration_flags(self.prop).flagged
            related = list(self.table.exception_children(visit.ref.decl_id))
            if typedef.base is not None:
                related.insert(0, typedef.base)
            for decl_id in related:
                if decl_id in flagged:
                    yield self.visit(self.table.typedef_of(decl_id).handle(), visit)

    def at_field(
        self, visit: _Visit, owned: _OwnerField, found: _Found
    ) -> JsonRepresentationCulprit:
        """The culprit *found* in field *owned* of *visit*."""
        typedef = self.table.typedef_of(visit.ref.decl_id)
        through: Through = ((owned.name, visit.ref), *self.path(visit))
        if found.is_key:
            # A key bad whatever the declaration's parameters stand for is shown as declared,
            # so the text does not grow with the instantiation.
            declared = self.structural(
                owned.declared, self.deferred | frozenset(typedef.type_params)
            )
            key = declared.typ if declared is not None and declared.is_key else found.typ
            return self.key_argument(visit, through) or BadDictKeyField(
                typedef, owned.name, key, through
            )
        # A template bad whatever its parameters stand for (probed with a good type) is
        # shown as declared; otherwise as the reference instantiates it.
        closed = substitute(owned.declared, {param: IntType() for param in typedef.type_params})
        field_type = owned.declared if self.structural(closed) is not None else owned.instance
        return NonDataField(typedef, owned.name, field_type, found.typ, through)

    def path(self, visit: _Visit) -> Through:
        """The fields that reach *visit*'s owner, innermost first."""
        return tuple(
            (link.via, link.parent.ref)
            for link in self.chain(visit)
            if link.parent is not None and link.via is not None
        )

    def chain(self, visit: _Visit) -> list[_Visit]:
        """*visit* and its ancestors, innermost first."""
        links = [visit]
        while links[-1].parent is not None:
            links.append(links[-1].parent)
        return links

    def key_argument(self, visit: _Visit, through: Through) -> BadKeyArgument | None:
        """The outermost reference on the way to *visit* that supplies a bad dict-key argument.

        A key argument's dict key lives inside the declaration it is supplied to, so the
        culprit keeps that field path in *through*.
        """
        for link in reversed(self.chain(visit)):
            target = self.table.typedef_of(link.ref.decl_id)
            key_params = self.table.declaration_flags(self.prop).key_params[link.ref.decl_id]
            for param, argument in zip(target.type_params, _type_args(link.ref)):
                if param in key_params and not self.key_ok(argument):
                    source, field_name = self.naming_field(link)
                    return BadKeyArgument(source, field_name, target, param, argument, through)
        return None

    def naming_field(self, link: _Visit) -> tuple[TypeDef | None, str | None]:
        """The nearest ancestor of *link* with a field whose declared type names its reference,
        and that field; ``(None, None)`` when no field does (the type argument supplies it)."""
        child = link
        while child.parent is not None:
            parent, name = child.parent, child.via
            if (
                name is not None
                and self.pool.identity(link.ref) in self.fields(parent.ref)[name].literals
            ):
                return self.table.typedef_of(parent.ref.decl_id), name
            child = parent
        return None, None


def _key_satisfies_hashable(
    key: Type, table: TypeTable, has_given: BuiltinGiven | None, allow_inference: bool
) -> bool:
    return (has_given is not None and has_given(key, BuiltinTrait.HASHABLE)) or satisfies(
        key, BuiltinTrait.HASHABLE, table, has_given, allow_inference=allow_inference
    )


def satisfies(
    t: Type,
    kind: BuiltinTrait,
    table: TypeTable,
    has_given: BuiltinGiven | None,
    *,
    allow_inference: bool = False,
) -> bool:
    """Return ``True`` if a value of type ``t`` satisfies *kind*.

    Structural: every scalar satisfies every kind; a function, ``unit`` or trait type
    satisfies none, transitively (a container/record/enum/exception that reaches one
    at any depth is itself disqualified — the nominal case defers to
    :meth:`TypeTable.nominal_satisfies`). The kind's :class:`LeafPolicy` decides the
    rest: ``array`` and ``dict`` recurse into their parts for ``Eq`` and ``Decodable``
    and fail ``Hashable`` outright; a ``dict`` key must also be ``Hashable`` for
    ``Decodable`` (an exact given suffices). Every exception and opaque record fails
    ``Decodable``; opaque records also fail ``Eq`` and ``Hashable``.
    ``unit`` is accepted as a whole ``Decodable`` type only by the goal solver.

    A bare type variable, the bottom type, and an unresolved inference
    variable — anywhere, including nested inside an array/dict/nominal
    argument — satisfy *kind* when ``has_given`` is ``None``
    (open-world mode: the bound is deferred to wherever the type is actually
    instantiated). Otherwise a type variable needs an exact given; every type-variable
    leaf asks the same oracle (:func:`~agnette.agl.semantics.traits.solve_goal` builds
    it from the declaration's givens, which include supertraits). ``allow_inference``
    provisionally accepts inference variables without recording any Hashable proofs.
    """
    match t:
        case TypeVarType():
            return has_given is None or has_given(t, kind)
        case BottomType():
            return has_given is None
        case InferenceVarType():
            return allow_inference or has_given is None
        case FunctionType() | UnitType() | TraitType():
            return False
        case ArrayType():
            return LEAF_POLICIES[_trait_data_property(kind)].recurse_containers and satisfies(
                t.elem, kind, table, has_given, allow_inference=allow_inference
            )
        case DictType():
            policy = LEAF_POLICIES[_trait_data_property(kind)]
            return (
                policy.recurse_containers
                and (
                    policy.dict_key_ok is None
                    or _key_satisfies_hashable(t.key, table, has_given, allow_inference)
                )
                and satisfies(t.key, kind, table, has_given, allow_inference=allow_inference)
                and satisfies(t.value, kind, table, has_given, allow_inference=allow_inference)
            )
        case RecordType() | EnumType() | ExceptionType():
            return table.nominal_satisfies(t, kind, has_given, allow_inference=allow_inference)
        case TextType() | JsonType() | BoolType() | IntType() | DecimalType():
            return True
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


def comparable_shape(left: Type, right: Type, table: TypeTable) -> bool:
    """Whether ``left`` and ``right`` have comparable shapes, ``Eq`` aside.

    Equality (``=``, ``!=``) and literal patterns require both operands to
    have the **same** type after the single ``int → decimal`` widening, or one
    operand's type to widen nominally to the other's (:func:`_nominal_widens`,
    either direction): an enum compares with its members and with a wider
    enum, an exception with its ancestors. Unlike
    :func:`~agnette.agl.semantics.types.is_assignable`, ``json`` does **not** absorb
    JSON-shaped scalars here: ``json = json`` is allowed but ``json`` vs any
    non-``json`` type is a static error. Each operand must also satisfy the
    ``Eq`` goal (``semantics.traits``).
    """
    return (
        same_comparison_type(left, right)
        or _nominal_widens(table, left, right)
        or _nominal_widens(table, right, left)
    )


def same_comparison_type(left: Type, right: Type) -> bool:
    """Whether ``left`` and ``right`` are one type up to conversion, or the int/decimal pair."""
    if left == right:
        return convertible(left, right)
    numeric = (IntType, DecimalType)
    return (
        isinstance(left, numeric)
        and isinstance(right, numeric)
        and not (left.aliases and right.aliases)
    )


# ---------------------------------------------------------------------------
# JSON convertibility and cast classification
# ---------------------------------------------------------------------------


def is_json_convertible(t: Type, table: TypeTable) -> bool:
    """Return ``True`` if ``t`` has a JSON representation.

    The scalars (``text``/``json``/``bool``/``int``/``decimal``) convert
    directly; an ``array`` converts iff its element type does; a ``dict``
    converts iff its key is ``Hashable`` and its value type converts; a
    record or exception
    converts to a JSON object of its fields and an enum
    to its member's tag (with the member's fields, if any has one), so a
    nominal converts iff no non-data type is reachable from its declaration
    (:meth:`TypeTable.nominal_is_json_convertible`). The non-data types —
    ``unit`` and function types — have no representation at all.

    A free type variable is never convertible, its own arm here and, for a
    nominal, in its type arguments: casts are compiled once and type arguments
    are erased, so a ``T`` later instantiated with a function type would
    otherwise reach the conversion at runtime. Note the deliberate asymmetry with the
    declaration-level fixpoint, which correctly treats a type variable in a
    field template as *not* a problem — that is what its relevant-parameter
    analysis is for.

    This is what an explicit ``as json`` cast accepts. It is deliberately
    wider than :func:`~agnette.agl.semantics.types.is_scalar_json_shaped` (what
    an *implicit* coercion absorbs).
    """
    match t:
        case TextType() | JsonType() | BoolType() | IntType() | DecimalType():
            return True
        case ArrayType():
            return is_json_convertible(t.elem, table)
        case DictType():
            # A hashable key always has a JSON wire form (text/stringified/
            # entries — chosen at encode/schema time by its DictKeyForm).
            return (
                dict_key_is_hashable(t.key, table)
                and is_json_convertible(t.key, table)
                and is_json_convertible(t.value, table)
            )
        case ExceptionType():
            return table.nominal_is_json_convertible(t)
        case RecordType() | EnumType():
            return table.nominal_is_json_convertible(t) and not any(
                contains_type_var(arg) for arg in t.type_args
            )
        case (
            UnitType()
            | FunctionType()
            | TraitType()
            | BottomType()
            | TypeVarType()
            | InferenceVarType()
        ):
            return False
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


def is_extern_keyable(t: Type, table: TypeTable) -> bool:
    """Return ``True`` if every ``dict`` in *t* has an extern-keyable key.

    Structural, like :func:`is_json_convertible`, except that a function type
    recurses into its parameter and result types (a companion builds a
    callback's arguments), and a free type variable passes (an extern
    signature's own type parameters are not erased). The only obstacle is a
    ``dict`` whose key is not ``Hashable`` anywhere
    (:attr:`~agnette.agl.semantics.type_table.DataProperty.EXTERN_KEYABLE`): a
    companion inserts keys into parameter dicts and returns dicts whose keys
    are inserted. A ``dict``'s key is checked directly
    (:func:`dict_key_is_hashable_assuming_type_vars`) and only its value
    recurses; a nominal delegates to the table.
    """
    if isinstance(t, DictType):
        return dict_key_is_hashable_assuming_type_vars(t.key, table) and is_extern_keyable(
            t.value, table
        )
    if isinstance(t, (RecordType, EnumType, ExceptionType)):
        return table.nominal_is_extern_keyable(t)
    return all(is_extern_keyable(child, table) for child in type_children(t))


def is_assignable_in(table: TypeTable, value_type: Type, target_type: Type) -> bool:
    """Return whether a value is assignable to a target in *table*'s nominal context.

    The pure :func:`semantics.types.is_assignable` rules apply unchanged.  In
    addition, a member record is assignable to an enum when it occurs in that
    enum instantiation's declared member set, and an exception is assignable
    to any exception in its base chain. This is deliberately a top-level,
    directed relation: containers remain invariant. An enum is assignable to
    another enum exactly when its constructor set is a subset of the target's.
    """
    return is_assignable(value_type, target_type) or _nominal_widens(table, value_type, target_type)


_SCALAR_TYPES: tuple[Type, ...] = (BoolType(), IntType(), DecimalType(), TextType(), JsonType())


def has_widening_sources(table: TypeTable, target_type: Type) -> bool:
    """Return whether :func:`is_assignable_in` accepts types other than *target_type* itself.

    The bottom type, assignable everywhere, is not counted.
    """
    if isinstance(target_type, EnumType):
        return True
    if isinstance(target_type, ExceptionType):
        return bool(table.exception_children(target_type.decl_id))
    return any(
        is_assignable(source, target_type) for source in _SCALAR_TYPES if source != target_type
    )


def _is_member(table: TypeTable, record: RecordType, enum: EnumType) -> bool:
    """Whether *record* is a member of *enum*, with convertible type arguments."""
    return any(
        member == record and all(map(convertible, record.type_args, member.type_args))
        for member in table.enum_members(enum)
    )


def _nominal_widens(table: TypeTable, value_type: Type, target_type: Type) -> bool:
    """Return whether *value_type* widens to *target_type* as a member, sub-enum, or subtype.

    Widening reads through the aliases of the two types, not of their type arguments.
    """
    if isinstance(value_type, RecordType) and isinstance(target_type, EnumType):
        return _is_member(table, value_type, target_type)
    if isinstance(value_type, EnumType) and isinstance(target_type, EnumType):
        if (
            table.get_by_id(value_type.decl_id) is None
            or table.get_by_id(target_type.decl_id) is None
        ):
            return False
        return all(
            _is_member(table, member, target_type) for member in table.enum_members(value_type)
        )
    if isinstance(value_type, ExceptionType) and isinstance(target_type, ExceptionType):
        return table.is_exception_ancestor(target_type.decl_id, value_type.decl_id)
    return False


def json_cast_hint(value_type: Type, target_type: Type, table: TypeTable) -> str:
    """Return a diagnostic clause naming an explicit ``as json`` cast, or ``""``.

    Directional: it only ever fires in the *value → json* direction, when
    ``target_type`` is ``json`` and ``value_type`` is accepted by an explicit
    ``as json`` cast (:func:`is_json_convertible`) but not implicitly absorbed
    by assignment (:func:`~agnette.agl.semantics.types.is_scalar_json_shaped`) —
    an ``array``/``dict`` (of JSON-shaped elements) or a JSON-convertible
    record/enum/exception. It never fires when ``value_type`` is ``json`` and
    ``target_type`` is something else: an explicit ``as json`` cast is not the
    fix for *that* mismatch.
    """
    if not isinstance(target_type, JsonType):
        return ""
    if is_scalar_json_shaped(value_type):
        return ""
    if not is_json_convertible(value_type, table):
        return ""
    return " Only scalar values are implicitly absorbed into json; use an explicit 'as json' cast."


def decode_source_of(source: Type) -> DecodeSource | None:
    """The wire kind of a ``text`` or ``json`` *source*, else ``None``.

    A fallible cast from a wire-kind source decodes through its target's descriptor; the only
    other fallible cast, narrowing ``decimal`` to ``int``, converts directly.
    """
    if isinstance(source, TextType):
        return DecodeSource.TEXT
    if isinstance(source, JsonType):
        return DecodeSource.JSON
    return None


def cast_classification(source: Type, target: Type, table: TypeTable) -> CastKind:
    """Classify a cast from source to target type.

    Bottom sources, targets that are type parameters, and casts no data value takes part
    in are decided here; every other pair by
    :func:`agnette.agl.ir.cast_plans.cast_plan` over the two types' terms, whose shapes
    are read from *table*.
    """
    # A target is a resolved annotation, never an inference variable.
    target = cast(CheckedType, target)
    # A raise expression never reaches the conversion.
    if isinstance(source, BottomType):
        return CastKind.TOTAL_NOOP
    # A trait type is a non-data handle: nothing converts to or from it.
    if isinstance(source, TraitType) or isinstance(target, TraitType):
        return CastKind.STATIC_ERROR
    # Only an assignable source (the parameter itself) holds under the rigid variable;
    # other casts involving variables are left to :func:`as_cast_classification`.
    if isinstance(target, TypeVarType):
        return CastKind.TOTAL_NOOP if is_assignable(source, target) else CastKind.STATIC_ERROR
    # Non-data values neither convert nor are converted to, and an exception is never
    # read from text.
    if isinstance(source, (UnitType, FunctionType)) or isinstance(target, (UnitType, FunctionType)):
        return CastKind.STATIC_ERROR
    if isinstance(source, TextType) and isinstance(target, ExceptionType):
        return CastKind.STATIC_ERROR

    builder = table.shape_builder()
    leaves: dict[str, int] = {}
    plan = cast_plan(builder.term(source, leaves), builder.term(target, leaves), builder.world)
    match plan.action:
        case CastAction.KEEP:
            # A member record or an exception keeps its value under a wider type.
            if source != target and isinstance(source, (RecordType, ExceptionType)):
                return CastKind.IDENTITY_UPCAST
            return CastKind.TOTAL_NOOP
        case CastAction.WIDEN:
            return CastKind.TOTAL_NOOP
        case CastAction.SHOW:
            return CastKind.TOTAL_RENDER
        case CastAction.ENCODE:
            return CastKind.TOTAL_JSON
        case CastAction.CHECK:
            return CastKind.NOMINAL_DOWNCAST
        case CastAction.NARROW | CastAction.PARSE | CastAction.DECODE:
            return CastKind.FALLIBLE
        case CastAction.NONE:
            return CastKind.STATIC_ERROR
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


def as_cast_classification(source: Type, target: Type, table: TypeTable) -> CastKind:
    """Classify ``source as target``, either type possibly mentioning type variables.

    :func:`cast_classification` under rigid variables where that is a no-op, an upcast or a
    rendering, which hold under every instantiation. Any other cast between types mentioning
    variables is ``GENERIC`` if some types for them make it valid, else ``STATIC_ERROR``.
    """
    kind = cast_classification(source, target, table)
    names = free_type_vars(source) | free_type_vars(target)
    if not names or kind in (
        CastKind.TOTAL_NOOP,
        CastKind.IDENTITY_UPCAST,
        CastKind.TOTAL_RENDER,
    ):
        return kind
    if _may_cast(source, target, names, table):
        return CastKind.GENERIC
    return CastKind.STATIC_ERROR


def _may_cast(source: Type, target: Type, names: frozenset[str], table: TypeTable) -> bool:
    """Whether some types for the variables *names* make ``source as target`` valid."""
    non_data = (UnitType, FunctionType, TraitType)
    if isinstance(target, non_data):
        return False
    if isinstance(target, TypeVarType):
        # ``()`` is its own value under ``unit`` and ``text``.
        return not isinstance(source, (FunctionType, TraitType))
    if isinstance(source, TypeVarType):
        return True
    if isinstance(source, non_data):
        return False
    # A ``text`` target renders any other source, so it never gets here.
    if isinstance(target, JsonType):
        # ``text`` stands for every data type: it is ``Hashable``, so it fills any ``dict`` key.
        return is_json_convertible(substitute(source, dict.fromkeys(names, TextType())), table)
    if isinstance(source, (TextType, JsonType)):
        return True
    return _may_coincide(source, target, names, table)


def _may_coincide(source: Type, target: Type, names: frozenset[str], table: TypeTable) -> bool:
    """Whether some types for the variables *names* give a value of *source* the type *target*.

    The two unify, or some member records of two enum or record sides do.
    """
    # One variable per name, shared by the two sides.
    subst: dict[str, Type] = {name: InferenceVarType() for name in names}
    source, target = substitute(source, subst), substitute(target, subst)

    def members(typ: Type) -> Iterable[Type]:
        if isinstance(typ, EnumType):
            return table.enum_members(typ)
        return (typ,) if isinstance(typ, RecordType) else ()

    return types_can_unify(source, target) or any(
        types_can_unify(left, right) for left in members(source) for right in members(target)
    )


# ---------------------------------------------------------------------------
# Prelude type shapes — the single source of truth for built-in nominal types
#
# These ``TypeDef`` literals are the canonical shapes of AgL's built-in prelude
# types and of the standard-library enums whose values the host builds.
# ``create_seeded_type_table``, the scope resolver's builtin constructor-candidate
# seeding, ``TypeEnvironment`` init seeding, and builtin shape validation in the
# type builder all read these same literals — there is exactly one definition of
# each shape.
# ---------------------------------------------------------------------------


#: The type of the builtin ``path`` alias, for seeded fields declared with it.
_PATH_FIELD_TYPE: Type = BUILTIN_ALIAS_TYPES[PATH_TYPE_NAME]


def _standard(fields: tuple[tuple[str, Type], ...]) -> tuple[ParamZone, ...]:
    """Return one ``ParamZone.STANDARD`` per entry of *fields*."""
    return (ParamZone.STANDARD,) * len(fields)


#: A reserved field's host-side default: a scalar, or a nullary enum member by identity.
type ReservedFieldDefault = BoolValue | TextValue | NominalId


def _builtin_enum_defs(
    name: str,
    variants: tuple[tuple[str, tuple[tuple[str, Type], ...]], ...],
    *,
    type_params: tuple[str, ...] = (),
    field_defaults: Mapping[str, ReservedFieldDefault] = MappingProxyType({}),
) -> tuple[TypeDef, tuple[TypeDef, ...]]:
    """Build canonical enum and scoped record-member definitions for the prelude.

    A member field named in *field_defaults* has that declared default; pass
    the same mapping to :func:`_member_field_default_values` for
    :data:`RESERVED_FIELD_DEFAULT_VALUES`.
    """
    scope_path = (name,)
    member_defs = tuple(
        TypeDef(
            kind="record",
            name=member_name,
            module_id=RESERVED_ID,
            scope_path=scope_path,
            type_params=tuple(
                param
                for param in type_params
                if any(param in free_type_vars(field_type) for _field, field_type in fields)
            ),
            fields=fields,
            field_kinds=_standard(fields),
            field_has_default=tuple(field in field_defaults for field, _type in fields),
            decl_node_id=require_reserved_enum_member_id(name, member_name),
        )
        for member_name, fields in variants
    )
    members = tuple(cast(RecordType, member.generic_handle()) for member in member_defs)
    return (
        TypeDef(
            kind="enum",
            name=name,
            module_id=RESERVED_ID,
            type_params=type_params,
            members=members,
        ),
        member_defs,
    )


_AGENT_NATIVE_MEMBERS: tuple[tuple[str, tuple[tuple[str, Type], ...]], ...] = (
    ("AgentClaude", (("model", TextType()), ("thinking", TextType()))),
    ("AgentCodex", (("model", TextType()), ("thinking", TextType()))),
    ("AgentPi", (("provider", TextType()), ("model", TextType()), ("thinking", TextType()))),
)
# Every native member field defaults to ``""``; ``AgentCommand``'s command has none.
_AGENT_FIELD_DEFAULTS: Mapping[str, ReservedFieldDefault] = {
    field: TextValue("") for _member, fields in _AGENT_NATIVE_MEMBERS for field, _type in fields
}
_AGENT_DEF, _AGENT_MEMBER_DEFS = _builtin_enum_defs(
    "Agent",
    (("AgentCommand", (("command", TextType()),)), *_AGENT_NATIVE_MEMBERS),
    field_defaults=_AGENT_FIELD_DEFAULTS,
)
_SESSION_TRANSPORT_DEF, _SESSION_TRANSPORT_MEMBER_DEFS = _builtin_enum_defs(
    "SessionTransport", (("Cli", ()), ("Rpc", ()))
)

# ``AgentSandbox``'s ``Disabled``/``Native`` members are inline, fresh
# records scoped under it, like every other builtin enum's members. Its third
# member instead reuses the standalone ``Sandbox`` record's own identity
# (mirroring how ``Optional`` reuses ``Option``'s ``Some``/``None``): the
# value IS a ``Sandbox`` record, so a ``Sandbox`` constructed on its own
# widens into an ``AgentSandbox`` slot with no rewrapping.


def _agent_sandbox_spellings(member: str) -> ExternalName:
    """Return the ``@name`` spellings of ``AgentSandbox``'s *member*."""
    name, *extra_names = AGENT_SANDBOX_ALIASES[member]
    return ExternalName(name=name, extra_names=tuple(extra_names))


_AGENT_SANDBOX_DISABLED_DEF = TypeDef(
    kind="record",
    name="Disabled",
    module_id=RESERVED_ID,
    scope_path=("AgentSandbox",),
    decl_node_id=require_reserved_enum_member_id("AgentSandbox", "Disabled"),
    external_name=_agent_sandbox_spellings("Disabled"),
)
_AGENT_SANDBOX_NATIVE_DEF = TypeDef(
    kind="record",
    name="Native",
    module_id=RESERVED_ID,
    scope_path=("AgentSandbox",),
    decl_node_id=require_reserved_enum_member_id("AgentSandbox", "Native"),
    external_name=_agent_sandbox_spellings("Native"),
)
_AGENT_SANDBOX_MEMBER_DEFS = (_AGENT_SANDBOX_DISABLED_DEF, _AGENT_SANDBOX_NATIVE_DEF)
_AGENT_SANDBOX_DEF = TypeDef(
    kind="enum",
    name="AgentSandbox",
    module_id=RESERVED_ID,
    members=(
        RecordType(
            name="Disabled",
            module_id=RESERVED_ID,
            scope_path=("AgentSandbox",),
            decl_id=require_reserved_enum_member_id("AgentSandbox", "Disabled"),
        ),
        RecordType(
            name="Native",
            module_id=RESERVED_ID,
            scope_path=("AgentSandbox",),
            decl_id=require_reserved_enum_member_id("AgentSandbox", "Native"),
        ),
        RecordType(name="Sandbox", module_id=RESERVED_ID, decl_id=_reserved_id("Sandbox")),
    ),
)

_OUTPUT_CONTRACT_OPTION_DEF, _OUTPUT_CONTRACT_OPTION_MEMBER_DEFS = _builtin_enum_defs(
    "OutputContractOption",
    (
        ("None", ()),
        (
            "Some",
            (
                (
                    "value",
                    RecordType(
                        name="OutputContract",
                        module_id=RESERVED_ID,
                        decl_id=_reserved_id("OutputContract"),
                    ),
                ),
            ),
        ),
    ),
)
_OPTION_DEF, _OPTION_MEMBER_DEFS = _builtin_enum_defs(
    "Option",
    (("None", ()), ("Some", (("value", TypeVarType("T")),))),
    type_params=("T",),
)
_OPTIONAL_DEFAULT_DEF = TypeDef(
    kind="record",
    name="Default",
    module_id=RESERVED_ID,
    scope_path=("Optional",),
    decl_node_id=require_reserved_enum_member_id("Optional", "Default"),
)
_OPTIONAL_DEF = TypeDef(
    kind="enum",
    name="Optional",
    module_id=RESERVED_ID,
    type_params=("T",),
    members=(
        RecordType(
            name="Some",
            type_args=(TypeVarType("T"),),
            module_id=RESERVED_ID,
            scope_path=("Option",),
            decl_id=require_reserved_enum_member_id("Option", "Some"),
        ),
        RecordType(
            name="None",
            module_id=RESERVED_ID,
            scope_path=("Option",),
            decl_id=require_reserved_enum_member_id("Option", "None"),
        ),
        RecordType(
            name="Default",
            module_id=RESERVED_ID,
            scope_path=("Optional",),
            decl_id=require_reserved_enum_member_id("Optional", "Default"),
        ),
    ),
)

_PARSE_ORIGIN_DEF, _PARSE_ORIGIN_MEMBER_DEFS = _builtin_enum_defs(
    "ParseOrigin",
    (
        ("Argument", ()),
        ("Environment", ()),
        ("Config", (("dir", _PATH_FIELD_TYPE),)),
        ("Program", ()),
    ),
)


def _with_reserved_ids(defs: Mapping[str, TypeDef]) -> Mapping[str, TypeDef]:
    """Stamp each canonical entry with the reserved identity its own key names.

    A prelude shape is keyed by the built-in name it defines, so its
    declaration identity is implied by that key; deriving it here rather than
    repeating ``_reserved_id("Name")`` in every entry keeps a shape from ever
    carrying another name's identity.
    """
    return {
        name: replace(typedef, decl_node_id=_reserved_id(name)) for name, typedef in defs.items()
    }


#: Reused as a walrus target below, one entry at a time, to derive each
#: shape's ``field_kinds`` from its own ``fields`` without repeating them;
#: annotated so each narrower assignment type-checks against this declared
#: type rather than the first literal's.
_fields: tuple[tuple[str, Type], ...]

_PRELUDE_SHAPES: Mapping[str, TypeDef] = {
    "ShellResult": TypeDef(
        kind="record",
        name="ShellResult",
        module_id=RESERVED_ID,
        fields=(
            _fields := (
                ("stdout", TextType()),
                ("exit-code", IntType()),
                ("stderr", TextType()),
            )
        ),
        field_kinds=_standard(_fields),
    ),
    "Agent": _AGENT_DEF,
    "OutputContract": TypeDef(
        kind="record",
        name="OutputContract",
        module_id=RESERVED_ID,
        fields=(
            _fields := (
                ("target-type", TextType()),
                ("codec-name", TextType()),
                ("strict-json", JsonType()),
                ("format-instructions", TextType()),
                ("json-schema", JsonType()),
            )
        ),
        field_kinds=_standard(_fields),
    ),
    "OutputContractOption": _OUTPUT_CONTRACT_OPTION_DEF,
    "AgentRequest": TypeDef(
        kind="record",
        name="AgentRequest",
        module_id=RESERVED_ID,
        fields=(
            _fields := (
                (
                    "agent",
                    EnumType(name="Agent", module_id=RESERVED_ID, decl_id=_reserved_id("Agent")),
                ),
                ("prompt", TextType()),
                (
                    "target-type",
                    standard_option_type(TextType()),
                ),
                (
                    "format-instructions",
                    standard_option_type(TextType()),
                ),
                (
                    "json-schema",
                    standard_option_type(JsonType()),
                ),
                ("attempt", IntType()),
                (
                    "previous-error",
                    standard_option_type(TextType()),
                ),
                ("metadata", JsonType()),
                (
                    "sandbox",
                    EnumType(
                        name="AgentSandbox",
                        module_id=RESERVED_ID,
                        decl_id=_reserved_id("AgentSandbox"),
                    ),
                ),
            )
        ),
        field_kinds=_standard(_fields),
    ),
    "SessionTransport": _SESSION_TRANSPORT_DEF,
    "Session": TypeDef(
        kind="record",
        name="Session",
        module_id=RESERVED_ID,
        fields=(
            _fields := (
                ("id", TextType()),
                (
                    "agent",
                    EnumType(name="Agent", module_id=RESERVED_ID, decl_id=_reserved_id("Agent")),
                ),
                (
                    "transport",
                    EnumType(
                        name="SessionTransport",
                        module_id=RESERVED_ID,
                        decl_id=_reserved_id("SessionTransport"),
                    ),
                ),
                (
                    "sandbox",
                    EnumType(
                        name="AgentSandbox",
                        module_id=RESERVED_ID,
                        decl_id=_reserved_id("AgentSandbox"),
                    ),
                ),
            )
        ),
        field_kinds=_standard(_fields),
        opaque=True,
    ),
    "SessionStats": TypeDef(
        kind="record",
        name="SessionStats",
        module_id=RESERVED_ID,
        fields=(
            _fields := (
                ("input-tokens", IntType()),
                ("output-tokens", IntType()),
                ("cost", DecimalType()),
                ("context-percent", DecimalType()),
            )
        ),
        field_kinds=_standard(_fields),
    ),
    "SessionError": TypeDef(
        kind="exception",
        name="SessionError",
        module_id=RESERVED_ID,
        fields=(_fields := (("operation", TextType()),)),
        base=_reserved_id("Exception"),
        field_kinds=_standard(_fields),
    ),
    "Sandbox": TypeDef(
        kind="record",
        name="Sandbox",
        module_id=RESERVED_ID,
        fields=(
            _fields := (
                ("memory", standard_optional_type(TextType())),
                ("swap", standard_optional_type(TextType())),
                ("settings", standard_option_type(_PATH_FIELD_TYPE)),
                ("patch", BoolType()),
            )
        ),
        field_kinds=_standard(_fields),
        field_has_default=(True, True, True, True),
    ),
    "AgentSandbox": _AGENT_SANDBOX_DEF,
}

BUILTIN_PRELUDE_TYPE_DEFS: Mapping[str, TypeDef] = _with_reserved_ids(_PRELUDE_SHAPES)

# Generic ``Option`` template under the reserved sentinel (type parameter ``T``,
# variants ``None``/``Some(value: T)``), matching the shape of the concrete
# ``Option[text]``/``Option[json]`` prelude constants, so a program loaded
# without the standard library can still resolve its member set on
# ``Option`` handles.
OPTION_TYPE_DEF = replace(_OPTION_DEF, decl_node_id=_reserved_id("Option"))
OPTIONAL_TYPE_DEF = replace(_OPTIONAL_DEF, decl_node_id=_reserved_id("Optional"))
PARSE_ORIGIN_TYPE_DEF = replace(_PARSE_ORIGIN_DEF, decl_node_id=_reserved_id("ParseOrigin"))
BUILTIN_PRELUDE_MEMBER_TYPE_DEFS: Mapping[DeclId, TypeDef] = {
    member.decl_node_id: member
    for member in (
        *_AGENT_MEMBER_DEFS,
        *_OUTPUT_CONTRACT_OPTION_MEMBER_DEFS,
        *_SESSION_TRANSPORT_MEMBER_DEFS,
        *_OPTION_MEMBER_DEFS,
        _OPTIONAL_DEFAULT_DEF,
        *_PARSE_ORIGIN_MEMBER_DEFS,
        *_AGENT_SANDBOX_MEMBER_DEFS,
        # ``AgentSandbox``'s ``Sandbox`` member reuses the standalone ``Sandbox``
        # record's own identity (see above), so its member-lookup entry is that
        # same record's own canonical ``TypeDef`` rather than a fresh one.
        BUILTIN_PRELUDE_TYPE_DEFS["Sandbox"],
    )
}

# ---------------------------------------------------------------------------
# Reserved-record field defaults, as host-side constants
#
# An ordinary program's own constructor field default is an ``IrExpr``,
# evaluated once the program is fully linked
# (``IrInterpreter.default_for_field`` against ``NominalDescriptor.field_defaults``
# — see ``runtime.convert.decode_value``'s ``default_resolver``). A host
# engine setting decodes from a CLI flag or config entry *before* any program
# exists, so no evaluator is reachable there; the defaults of ``Sandbox`` and
# of the ``Agent`` members are nevertheless plain constants (``Default``,
# ``None``, ``true``, ``""``). The seeded ``TypeDef`` carries only
# ``field_has_default``; this table holds each default as a constant (a
# nullary enum member by its identity). The lowerer gives the reserved
# descriptors the same constants as IR (``lower.lowerer.reserved_field_defaults``),
# so a program loaded without the standard library constructs these types
# with them too; a standard declaration supersedes the reserved one, so its
# own source defaults win.
# ---------------------------------------------------------------------------


def _member_field_default_values(
    member_defs: tuple[TypeDef, ...], field_defaults: Mapping[str, ReservedFieldDefault]
) -> dict[DeclId, Mapping[int, ReservedFieldDefault]]:
    """Index *field_defaults* by field position for each member declaring one of them."""
    return {
        member.decl_node_id: {
            index: field_defaults[field]
            for index, (field, _type) in enumerate(member.fields)
            if field in field_defaults
        }
        for member in member_defs
        if any(field in field_defaults for field, _type in member.fields)
    }


RESERVED_FIELD_DEFAULT_VALUES: Mapping[DeclId, Mapping[int, ReservedFieldDefault]] = {
    _reserved_id("Sandbox"): {
        0: NominalId(require_reserved_enum_member_id("Optional", "Default")),
        1: NominalId(require_reserved_enum_member_id("Optional", "Default")),
        2: NominalId(require_reserved_enum_member_id("Option", "None")),
        3: BoolValue(True),
    },
    **_member_field_default_values(_AGENT_MEMBER_DEFS, _AGENT_FIELD_DEFAULTS),
}


def reserved_field_default(decl_id: DeclId, field_index: int) -> Value:
    """Return one reserved record's *field_index*'th field's host-side constant default.

    The decode-time default-fill seam for a host engine setting
    (``runtime.engine_config.decode_engine_raw``'s ``default_resolver``);
    see :data:`RESERVED_FIELD_DEFAULT_VALUES`. *decl_id* names a reserved
    record with defaulted fields (``Sandbox`` or an ``Agent`` member). Keyed
    sparsely by field index, so a field with no default is simply absent
    rather than representable as ``None``.
    """
    match RESERVED_FIELD_DEFAULT_VALUES[decl_id][field_index]:
        case NominalId() as member:
            return RecordValue(nominal=member, fields={})
        case scalar:
            return scalar


# ---------------------------------------------------------------------------
# Built-in exception shapes — the single source of truth for every entry of
# ``semantics.types.BUILTIN_EXCEPTIONS``.  ``fields`` holds each exception's
# OWN fields only (the root's ``message`` is NOT repeated on every concrete
# exception — see :meth:`TypeTable.exception_fields`, which flattens the
# ``base`` chain on demand).  ``field_kinds`` is likewise own-fields-only: the
# root's ``message`` is NAMED_ONLY, every other built-in exception field is
# STANDARD — see :meth:`TypeTable.field_kinds`.
# ---------------------------------------------------------------------------

_EXCEPTION_ROOT_ID: DeclId = _reserved_id("Exception")

# Shared field shape for CastError and ValueParseError: both report a failed
# type-directed conversion by its source/target type names and the raw value.
_CAST_LIKE_FIELDS: tuple[tuple[str, Type], ...] = (
    ("source-type", TextType()),
    ("target-type", TextType()),
    ("raw", TextType()),
)


_EXCEPTION_SHAPES: Mapping[str, TypeDef] = {
    "Exception": TypeDef(
        kind="exception",
        name="Exception",
        module_id=RESERVED_ID,
        fields=(_fields := (("message", TextType()),)),
        abstract=True,
        field_kinds=(ParamZone.NAMED_ONLY,) * len(_fields),
    ),
    "AgentCallError": TypeDef(
        kind="exception",
        name="AgentCallError",
        module_id=RESERVED_ID,
        fields=(
            _fields := (
                (
                    "agent",
                    EnumType(name="Agent", module_id=RESERVED_ID, decl_id=_reserved_id("Agent")),
                ),
                ("cause", TextType()),
                ("metadata", JsonType()),
            )
        ),
        base=_EXCEPTION_ROOT_ID,
        field_kinds=_standard(_fields),
    ),
    "AgentParseError": TypeDef(
        kind="exception",
        name="AgentParseError",
        module_id=RESERVED_ID,
        fields=(
            _fields := (
                (
                    "agent",
                    EnumType(name="Agent", module_id=RESERVED_ID, decl_id=_reserved_id("Agent")),
                ),
                ("target-type", TextType()),
                ("expected-schema", JsonType()),
                ("raw", TextType()),
                ("normalized-raw", TextType()),
                ("validation-errors", JsonType()),
                ("attempts", IntType()),
                ("metadata", JsonType()),
            )
        ),
        base=_EXCEPTION_ROOT_ID,
        field_kinds=_standard(_fields),
    ),
    "ExecError": TypeDef(
        kind="exception",
        name="ExecError",
        module_id=RESERVED_ID,
        fields=(
            _fields := (
                ("command", TextType()),
                ("exit-code", IntType()),
                ("stdout", TextType()),
                ("stderr", TextType()),
                ("timed-out", BoolType()),
            )
        ),
        base=_EXCEPTION_ROOT_ID,
        field_kinds=_standard(_fields),
    ),
    # ``python_type`` is the raising Python exception's class name, or empty for
    # a contract violation (no Python exception was involved).
    "ExternError": TypeDef(
        kind="exception",
        name="ExternError",
        module_id=RESERVED_ID,
        fields=(_fields := (("function", TextType()), ("python-type", TextType()))),
        base=_EXCEPTION_ROOT_ID,
        field_kinds=_standard(_fields),
    ),
    "MaxIterationsExceeded": TypeDef(
        kind="exception",
        name="MaxIterationsExceeded",
        module_id=RESERVED_ID,
        fields=(
            _fields := (
                ("limit", IntType()),
                ("condition", TextType()),
                ("last-condition-value", BoolType()),
                ("metadata", JsonType()),
            )
        ),
        base=_EXCEPTION_ROOT_ID,
        field_kinds=_standard(_fields),
    ),
    "MatchError": TypeDef(
        kind="exception",
        name="MatchError",
        module_id=RESERVED_ID,
        fields=(_fields := (("scrutinee-type", TextType()), ("scrutinee", JsonType()))),
        base=_EXCEPTION_ROOT_ID,
        field_kinds=_standard(_fields),
    ),
    "IndexError": TypeDef(
        kind="exception",
        name="IndexError",
        module_id=RESERVED_ID,
        fields=(_fields := (("index", IntType()), ("length", IntType()))),
        base=_EXCEPTION_ROOT_ID,
        field_kinds=_standard(_fields),
    ),
    "KeyError": TypeDef(
        kind="exception",
        name="KeyError",
        module_id=RESERVED_ID,
        fields=(_fields := (("key", TextType()),)),
        base=_EXCEPTION_ROOT_ID,
        field_kinds=_standard(_fields),
    ),
    "DuplicateKeyError": TypeDef(
        kind="exception",
        name="DuplicateKeyError",
        module_id=RESERVED_ID,
        fields=(_fields := (("key", TextType()),)),
        base=_EXCEPTION_ROOT_ID,
        field_kinds=_standard(_fields),
    ),
    "TypeError": TypeDef(
        kind="exception",
        name="TypeError",
        module_id=RESERVED_ID,
        base=_EXCEPTION_ROOT_ID,
    ),
    "ArithmeticError": TypeDef(
        kind="exception",
        name="ArithmeticError",
        module_id=RESERVED_ID,
        fields=(_fields := (("operation", TextType()),)),
        base=_EXCEPTION_ROOT_ID,
        field_kinds=_standard(_fields),
    ),
    # Statically prevented by scope/typecheck (assignment to immutable bindings
    # and undeclared names), but still listed as catchable runtime exceptions
    # for any runtime paths that bypass the static passes.
    "UndefinedVariableError": TypeDef(
        kind="exception",
        name="UndefinedVariableError",
        module_id=RESERVED_ID,
        fields=(_fields := (("name", TextType()),)),
        base=_EXCEPTION_ROOT_ID,
        field_kinds=_standard(_fields),
    ),
    "ImmutableBindingError": TypeDef(
        kind="exception",
        name="ImmutableBindingError",
        module_id=RESERVED_ID,
        fields=(_fields := (("name", TextType()), ("operation", TextType()))),
        base=_EXCEPTION_ROOT_ID,
        field_kinds=_standard(_fields),
    ),
    "Abort": TypeDef(
        kind="exception",
        name="Abort",
        module_id=RESERVED_ID,
        base=_EXCEPTION_ROOT_ID,
    ),
    # AgL: RecursionError raised when the call-depth limit is exceeded.
    "RecursionError": TypeDef(
        kind="exception",
        name="RecursionError",
        module_id=RESERVED_ID,
        fields=(_fields := (("limit", IntType()),)),
        base=_EXCEPTION_ROOT_ID,
        field_kinds=_standard(_fields),
    ),
    "CastError": TypeDef(
        kind="exception",
        name="CastError",
        module_id=RESERVED_ID,
        fields=_CAST_LIKE_FIELDS,
        base=_EXCEPTION_ROOT_ID,
        field_kinds=_standard(_CAST_LIKE_FIELDS),
    ),
    "ValueParseError": TypeDef(
        kind="exception",
        name="ValueParseError",
        module_id=RESERVED_ID,
        fields=_CAST_LIKE_FIELDS,
        base=_EXCEPTION_ROOT_ID,
        field_kinds=_standard(_CAST_LIKE_FIELDS),
    ),
    "JsonParseError": TypeDef(
        kind="exception",
        name="JsonParseError",
        module_id=RESERVED_ID,
        fields=(_fields := (("raw", TextType()),)),
        base=_EXCEPTION_ROOT_ID,
        field_kinds=_standard(_fields),
    ),
    "RangeError": TypeDef(
        kind="exception",
        name="RangeError",
        module_id=RESERVED_ID,
        base=_EXCEPTION_ROOT_ID,
    ),
    "CyclicValueError": TypeDef(
        kind="exception",
        name="CyclicValueError",
        module_id=RESERVED_ID,
        base=_EXCEPTION_ROOT_ID,
    ),
    "BlockedEffectError": TypeDef(
        kind="exception",
        name="BlockedEffectError",
        module_id=RESERVED_ID,
        base=_EXCEPTION_ROOT_ID,
    ),
}

BUILTIN_EXCEPTION_TYPE_DEFS: Mapping[str, TypeDef] = _with_reserved_ids(_EXCEPTION_SHAPES)


@dataclass(frozen=True, slots=True)
class DeclarationNames:
    """A record declaration's own and its fields' ``@name``/``@json-name`` spellings."""

    external_name: ExternalName = NO_EXTERNAL_NAME
    field_external_names: tuple[tuple[str, ExternalName], ...] = ()


def _builtin_trait_def(kind: BuiltinTrait) -> TraitDef:
    """Return the one definition of the builtin trait *kind*, at its reserved identity."""
    params = tuple(string.ascii_uppercase[: kind.arity])
    return TraitDef(
        name=kind.value,
        module_id=RESERVED_ID,
        scope_path=(),
        decl_node_id=RESERVED_TRAIT_IDS[kind],
        type_params=params,
        supertraits=tuple(
            TraitType(
                supertrait.value,
                tuple(TypeVarType(param) for param in params),
                RESERVED_ID,
                decl_id=RESERVED_TRAIT_IDS[supertrait],
            )
            for supertrait in kind.supertraits
        ),
        builtin=kind,
    )


def create_seeded_type_table(
    names: Mapping[DeclId, DeclarationNames] = MappingProxyType({}),
) -> TypeTable:
    """Return a fresh ``TypeTable`` pre-populated with built-in defs.

    Registers ``BUILTIN_PRELUDE_TYPE_DEFS`` (``ShellResult``,
    ``Agent``, ``OutputContract``, ``OutputContractOption``, ``AgentRequest``), the
    generic ``OPTION_TYPE_DEF`` and ``OPTIONAL_TYPE_DEF``, ``PARSE_ORIGIN_TYPE_DEF``,
    ``BUILTIN_EXCEPTION_TYPE_DEFS`` (every
    entry of ``semantics.types.BUILTIN_EXCEPTIONS``), and one trait def per
    :class:`BuiltinTrait`. A def whose reserved identity is in
    *names* carries those spellings: the loaded source declaration's, which is authoritative.
    """

    def named(typedef: TypeDef) -> TypeDef:
        found = names.get(typedef.decl_node_id)
        if found is None:
            return typedef
        return replace(
            typedef,
            external_name=found.external_name,
            field_external_names=found.field_external_names,
        )

    table = TypeTable()
    for typedef in BUILTIN_PRELUDE_MEMBER_TYPE_DEFS.values():
        table.register(named(typedef))
    for typedef in BUILTIN_PRELUDE_TYPE_DEFS.values():
        table.register(named(typedef))
    table.register(named(OPTION_TYPE_DEF))
    table.register(named(OPTIONAL_TYPE_DEF))
    table.register(named(PARSE_ORIGIN_TYPE_DEF))
    for typedef in BUILTIN_EXCEPTION_TYPE_DEFS.values():
        table.register(typedef)
    for kind in BuiltinTrait:
        table.register_trait(_builtin_trait_def(kind))
    return table
