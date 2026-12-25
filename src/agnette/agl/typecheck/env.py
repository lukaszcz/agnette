"""Type environment and output types for the AgL type checker.

``TypeEnvironment`` holds:
- The user-declared type namespace (records, enums, aliases, exceptions).
- The variable → Type binding table derived from the scope side tables.

``CheckedModule`` is the frozen output of the type-checking pass.
``AglTypeError`` is the fatal type error raised by the checker.
``EnvironmentFacts`` is the replayable journal of a ``TypeEnvironment``'s own facts.
``CheckedModuleImage`` is a data-only ``CheckedModule`` for cache persistence;
:meth:`CheckedModule.image` builds one, :meth:`CheckedModuleImage.rehydrate`
turns it back into an equivalent ``CheckedModule`` over a freshly prepared
environment.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import lru_cache, partial
from operator import attrgetter
from typing import TYPE_CHECKING, ClassVar, Literal, NamedTuple, Protocol, cast

from immutables import Map

if TYPE_CHECKING:
    from agnette.agl.scope.program import ResolvedModule
    from agnette.agl.typecheck.function_inference import FunctionSignatureRecord
    from agnette.agl.typecheck.references import FieldDefaultKey, References

from agnette.agl.diagnostics import AglTypeError as AglTypeError
from agnette.agl.diagnostics import (
    CycleAlias,
    Diagnostic,
    alias_cycle_error,
    wrong_type_argument_count,
)
from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.reserved_nominals import require_reserved_nominal_id
from agnette.agl.ir.static_keys import HostParamKey, StaticBindingKey
from agnette.agl.modules.ids import ENTRY_ID, ModuleId, SiteSpelling, site_spellings
from agnette.agl.scope.program import Speller, TopLevelSpeller
from agnette.agl.scope.symbols import (
    BindingRef,
    ConstructorRef,
    DeclarationKey,
    DeclarationSelection,
    ModuleResolution,
    OwnerMemberSelection,
    ScopePath,
    TypeSelection,
)
from agnette.agl.scope.type_names import (
    owner_type_expr,
    selection_node_id,
)
from agnette.agl.scope.type_owners import beneath
from agnette.agl.self_validation import self_validation_enabled
from agnette.agl.semantics.evidence import (
    DecodableEv,
    DerivedEv,
    EvidenceTerm,
    HostEvidenceTerms,
    ImpliedEv,
    ParseDefinitionEv,
    ParseReadingEv,
    ParseRefEv,
    walk_evidence,
)
from agnette.agl.semantics.instances import heads_overlap
from agnette.agl.semantics.persistent import PersistentDict
from agnette.agl.semantics.traits import ConstraintSpec
from agnette.agl.semantics.type_table import (
    AliasDef,
    DeclKey,
    InstanceDef,
    MethodDef,
    NominalOwner,
    TraitBinding,
    TraitDef,
    TraitMember,
    TypeDef,
    TypeTable,
    create_seeded_type_table,
)
from agnette.agl.semantics.types import (
    BUILTIN_ALIAS_TYPES,
    BUILTIN_EXCEPTIONS,
    BUILTIN_FALLBACK_TYPE_NAMES,
    BUILTIN_PRELUDE_TYPES,
    AliasRef,
    ArrayType,
    BoolType,
    CastSpec,
    DecimalType,
    DictType,
    EnumType,
    ExceptionType,
    FunctionType,
    IntType,
    JsonType,
    RecordType,
    TextType,
    TraitType,
    Type,
    TypeTemplate,
    TypeVarType,
    UnitType,
    contains_inference_var,
    iter_displayed_types,
    prepend_aliases,
    spelled_declaration,
)
from agnette.agl.syntax.nodes import Expr, Pattern, QualifierChain
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.syntax.types import AppliedT, NameT, TypeExpr, render_qualified_name
from agnette.agl.zones import ParamZone
from agnette.util.scoping import ScopedVar
from agnette.util.text import counted


def _split_scoped_type_name(name: str) -> tuple[ScopePath, str]:
    """Split a source spelling only at the environment's UI boundary."""
    *scope_path, declared_name = name.split("::")
    return tuple(scope_path), declared_name


def _join_scoped_type_name(scope_path: ScopePath, name: str) -> str:
    """Join a scope path and a declared name into a source spelling.

    Inverse of :func:`_split_scoped_type_name`.
    """
    return "::".join((*scope_path, name))


def _is_own_builtin_declaration(name: str, typ: Type) -> bool:
    """Return whether *typ* is a program's own ``builtin`` declaration of reserved *name*.

    A canonical binding for a built-in exception or prelude type name carries
    that name's fixed reserved identity (``ir.reserved_nominals``); a
    source ``builtin`` declaration of the same name instead carries its own
    declaration identity, wherever it is declared (a standard-library module
    included), which never equals the reserved one. *name* is always one of the reserved
    names, so it always has a reserved identity to compare against, and every
    binding of one is nominal.
    """
    assert isinstance(typ, (RecordType, EnumType, ExceptionType))
    return typ.decl_id != require_reserved_nominal_id(name)


type _MemberReader = Callable[[object], tuple[object, ...]]


def _make_member_getter(names: tuple[str, ...]) -> _MemberReader:
    """Build readers of dataclass field names, never records or their values."""
    if not names:
        return lambda source: ()
    read: attrgetter[object] = attrgetter(*names)
    if len(names) == 1:

        def singleton(source: object) -> tuple[object, ...]:
            value: object = read(source)
            return (value,)

        return singleton
    return cast(_MemberReader, read)


_member_getter = cast(
    Callable[[tuple[str, ...]], _MemberReader], lru_cache(maxsize=128)(_make_member_getter)
)


def _member_values(source: object, names: tuple[str, ...]) -> tuple[object, ...]:
    """Read *names* off *source*, in order."""
    return _member_getter(names)(source)


# ---------------------------------------------------------------------------
# _Record — shared behavior of this module's data records
# ---------------------------------------------------------------------------


class _Record:
    """Base of this module's frozen, slotted data records.

    ``__match_args__`` names a record's fields in declaration order, which is
    all its state amounts to, so the hooks below move that state by name.
    Restoring one ``CheckedModuleImage`` runs them thousands of times, which
    is why they read that tuple rather than the field tuple
    ``dataclass(frozen=True, slots=True)``'s own hooks rebuild per object.
    ``image``/``rehydrate`` carry a record's state across the same way.
    """

    __slots__ = ()
    __match_args__: ClassVar[tuple[str, ...]] = ()
    _read_members: ClassVar[_MemberReader] = _member_getter(())

    def __getstate__(self) -> tuple[object, ...]:
        return type(self)._read_members(self)

    def __setstate__(self, state: tuple[object, ...]) -> None:
        for name, value in zip(self.__match_args__, state):
            object.__setattr__(self, name, value)


def _pickles_by_name[T: _Record](cls: type[T]) -> type[T]:
    """Reinstate :class:`_Record`'s pickle hooks on a record class.

    ``dataclass(slots=True)`` rebuilds the class and puts its own hooks in the
    new body, where they would otherwise shadow the inherited ones.
    """
    setattr(cls, "_read_members", _member_getter(cls.__match_args__))
    setattr(cls, "__getstate__", _Record.__getstate__)
    setattr(cls, "__setstate__", _Record.__setstate__)
    return cls


# ---------------------------------------------------------------------------
# ParamSpec — per-parameter descriptor in a FunctionSignature
# ---------------------------------------------------------------------------


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class ParamSpec(_Record):
    """Full descriptor for one parameter in a ``FunctionSignature``.

    ``name``        — the declared parameter name.
    ``type``        — the resolved semantic type.
    ``kind``        — positional-only, standard, or named-only (from the AST).
    ``has_default`` — whether a default expression was provided.
    ``shell_command`` — whether ``@shell-command`` marks it.
    """

    name: str
    type: Type
    kind: ParamZone
    has_default: bool
    shell_command: bool = False


# ---------------------------------------------------------------------------
# FunctionSignature — full declared signature of a static def
# ---------------------------------------------------------------------------


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class FunctionSignature(_Record):
    """Full declared signature of a root or named-scope ``def``.

    Carries named/default/kind information needed for declared-name call sites.
    The value type (FunctionType) erases names/defaults/kinds.

    ``params``      — ordered list of ``ParamSpec`` (name, type, kind, has_default).
    ``result``      — the declared return type.
    ``type_params`` — tuple of type-parameter names for generic functions
                      (empty for non-generic functions).
    ``constraints`` — the declaration's constraint block, one ``ConstraintSpec``
                      per entry in source order. Empty for a declaration with
                      no ``{...}`` block.
    ``exempts``     — the warnings the declaration's ``@exempts`` declares its
                      call results exempt from; part of the signature so an
                      imported or cached function keeps them.
    ``shell_quoted`` — whether the declaration's ``@shell-quoted`` declares its
                      call results complete shell words; kept likewise.
    """

    params: tuple[ParamSpec, ...]
    result: Type
    type_params: tuple[str, ...] = ()
    constraints: tuple[ConstraintSpec, ...] = ()
    exempts: frozenset[str] = frozenset()
    shell_quoted: bool = False

    @property
    def value_type(self) -> FunctionType:
        """The function value type: parameter types to the result."""
        return FunctionType(params=tuple(param.type for param in self.params), result=self.result)


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class GenericTypeDef(_Record):
    """Template for a generic record or enum definition.

    ``kind``        — ``"record"`` or ``"enum"``.
    ``type_params`` — ordered tuple of type-parameter names.
    ``template``    — a bare ``RecordType``/``EnumType`` handle whose
                      ``type_args`` are ``TypeVarType`` nodes for each of
                      ``type_params``; field/variant shapes are looked up by
                      handle in the shared ``TypeTable``.
    """

    kind: str  # "record" | "enum"
    type_params: tuple[str, ...]
    template: RecordType | EnumType


class UnappliedGenericTypeError(AglTypeError):
    """A bare reference to a generic type is missing its type arguments.

    Raised in place of a plain ``AglTypeError`` at the point resolution
    already holds the unambiguously selected :class:`GenericTypeDef`, so a
    caller wanting to display it (the REPL's bare-type-entry echo) reads
    ``generic_def``/``display_name`` off the exception instead of resolving
    the name a second time. ``type_table`` is the checking environment's, which
    resolves the definition's members.
    """

    def __init__(
        self,
        display_name: str,
        generic_def: GenericTypeDef,
        *,
        span: SourceSpan | None,
        type_table: TypeTable,
    ) -> None:
        super().__init__(
            f"Generic type '{display_name}' takes "
            f"{counted(len(generic_def.type_params), 'type argument')}; "
            f"use '{display_name}[...]' to apply it.",
            span=span,
        )
        self.display_name = display_name
        self.generic_def = generic_def
        self.type_table = type_table


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class GenericAliasDef(_Record):
    """Resolved template for a parameterized type alias.

    ``type_params`` — ordered tuple of type-parameter names.
    ``template``    — alias body resolved in the alias-defining module with its
                      parameters represented as ``TypeVarType`` nodes.
    """

    type_params: tuple[str, ...]
    template: Type


@dataclass(frozen=True, slots=True)
class ProgramAliasResolution:
    """A program's lazily-resolvable cross-module alias identities, bundled with their resolver.

    Bundled as one unit -- never two independently optional parameters --
    so a declared alias key is never present without a live callable to
    resolve it: ``_ensure_program_alias_resolved`` trusts every key in
    ``keys`` to always have ``resolver`` available.
    """

    keys: frozenset[DeclKey]
    resolver: Callable[[DeclKey], Type | None]


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class MemberScheme(_Record):
    """What a trait member quantifies beside its trait's parameters.

    ``type_params`` — the member's own type parameters.
    ``constraints`` — the member's own constraint entries, after its trait's own.
    """

    type_params: tuple[str, ...]
    constraints: tuple[ConstraintSpec, ...]


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class ConstructorSignature(_Record):
    """Signature for one record, exception or trait constructor.

    ``field_names``     — ordered field names accepted by the constructor (a
                          trait's are its members).
    ``field_templates`` — field types (may contain ``TypeVarType`` nodes for
                          generic types).
    ``field_zones``     — each field's argument zone.
    ``field_has_default`` — whether each field has a declared default.
    ``field_schemes``   — each field's :class:`MemberScheme`, ``None`` unless it is a trait
                          member with type parameters or constraints of its own; such a
                          field's template mentions those parameters.
    ``result_template`` — the constructed nominal (may contain TypeVarType).
    ``type_params``     — type-parameter names for instantiation.
    ``constraints``     — obligations the constructed value carries over
                          ``type_params`` (a trait's supertraits).

    A signature recorded for an occurrence (``CheckedModule.constructor_signatures``) is
    what the occurrence was checked against: ``field_templates``, ``result_template`` and
    ``constraints`` are over the occurrence's type arguments, and a polymorphic member's
    template and scheme are over the type parameters its argument was checked with, renamed
    apart from those in scope.
    """

    field_names: tuple[str, ...]
    field_templates: tuple[Type, ...]
    field_zones: tuple[ParamZone, ...]
    field_has_default: tuple[bool, ...]
    field_schemes: tuple[MemberScheme | None, ...]
    result_template: RecordType | ExceptionType | TraitType
    type_params: tuple[str, ...]
    constraints: tuple[ConstraintSpec, ...] = ()

    @property
    def field_kinds(self) -> tuple[tuple[str, ParamZone], ...]:
        """The ``(field name, zone)`` pairs in field order."""
        return tuple(zip(self.field_names, self.field_zones, strict=True))

    def scheme_of(self, name: str) -> MemberScheme | None:
        """The scheme of field *name*, ``None`` for a monomorphic one."""
        return self.field_schemes[self.field_names.index(name)]

    def types(self) -> Iterator[Type]:
        """The types :meth:`mapped` rewrites: fields, result and constraint traits."""
        yield from self.field_templates
        yield self.result_template
        for spec in self.constraints:
            yield spec.trait

    def mapped(self, rewrite: Callable[[Type], Type]) -> ConstructorSignature:
        """This signature with *rewrite*, a type-preserving map, applied to :meth:`types`."""
        return replace(
            self,
            field_templates=tuple(rewrite(typ) for typ in self.field_templates),
            result_template=cast(
                RecordType | ExceptionType | TraitType, rewrite(self.result_template)
            ),
            constraints=tuple(
                ConstraintSpec(cast(TraitType, rewrite(spec.trait)), spec.name)
                for spec in self.constraints
            ),
        )


class OwnerMember(NamedTuple):
    """An inline enum member selected through its qualifying owner.

    ``member``      — the member record at the owner's type arguments.
    ``type_params`` — the owner alias's own type parameters, which ``member``
                      may mention; empty for an applied owner.
    """

    member: RecordType
    type_params: tuple[str, ...]


# ---------------------------------------------------------------------------
# ArgumentBindings — checker-computed call/pattern argument bindings
# ---------------------------------------------------------------------------


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class ArgumentBindings(_Record):
    """Checker-computed argument bindings for call-like constructs, keyed by node_id.

    The checker is the single source of truth for how each construct's
    positional, named, and bare-name-shorthand arguments map onto declared
    parameters or fields.  The lowerer reads these instead of re-running the
    binder.

    ``function_calls``
        Complete direct user-function ``Call.node_id`` → declaration-order
        argument tuple (one entry per parameter; ``None`` means "use the
        parameter's default"). A partial call's binding is its
        :class:`PartialCallSpec`.
    ``function_param_types``
        Direct user-function ``Call.node_id`` → concrete declaration-order parameter
        types after generic type-argument substitution.  The lowerer uses these
        types to insert call-site coercions without re-inferring generic arguments.
    ``constructor_calls``
        Complete record/enum/exception constructor ``Call.node_id`` → ordered
        ``{field_name: expr}`` mapping (every field bound; constructors have no
        defaults).
    ``constructor_patterns``
        Constructor-pattern ``Pattern.node_id`` → ordered ``(field_name,
        sub_pattern)`` pairs (partial patterns omit unmentioned fields).
    """

    function_calls: dict[int, tuple[Expr | None, ...]]
    function_param_types: dict[int, tuple[Type, ...]]
    constructor_calls: dict[int, dict[str, Expr]]
    constructor_patterns: dict[int, tuple[tuple[str, Pattern], ...]]


#: The lowering path of a partial call's underlying call.
type PartialCalleeKind = Literal["builtin", "declared", "constructor", "value"]


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class PartialCallSpec(_Record):
    """Checker-computed binding of a partial call, which produces a function.

    ``callee_kind`` identifies which lowering path the underlying call uses.
    ``arguments`` is ordered like the checked call binding for that callee
    (declaration order; field order for a constructor; as written for a
    ``"builtin"``, whose omitted parameters have no slot): each slot is the
    supplied argument expression, the produced-function parameter index a
    placeholder fills, or ``None`` for a defaulted parameter.
    """

    arguments: tuple[Expr | int | None, ...]
    callee_kind: PartialCalleeKind = "declared"


# ---------------------------------------------------------------------------
# Pattern-slot dereferencing — shared by the checker and its checked output
# ---------------------------------------------------------------------------


def dereference_slot_binding(
    node_id: int,
    *,
    resolution: Mapping[int, BindingRef],
    slot_resolution: Mapping[int, BindingRef],
) -> BindingRef | None:
    """Return *node_id*'s binding, following a pattern slot to its selection.

    Scope-created references to a field-directed pattern slot carry no final
    meaning of their own; the checker's ``slot_resolution`` supplies it.  The
    checker uses this while it builds the table and ``CheckedModule`` uses it
    afterwards, so both agree on what a slot reference denotes.
    """
    raw_binding = resolution.get(node_id)
    if raw_binding is None or raw_binding.slot_id is None:
        return raw_binding
    return slot_resolution.get(raw_binding.slot_id)


def dereference_slot_constructor_ref(
    node_id: int,
    *,
    resolution: Mapping[int, BindingRef],
    constructor_refs: Mapping[int, ConstructorRef],
    slot_constructor_refs: Mapping[int, ConstructorRef],
) -> ConstructorRef | None:
    """Return *node_id*'s constructor reference, following a pattern slot."""
    raw_binding = resolution.get(node_id)
    if raw_binding is None or raw_binding.slot_id is None:
        return constructor_refs.get(node_id)
    return slot_constructor_refs.get(raw_binding.slot_id)


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class ModuleTypeInterface(_Record):
    """Declaration bundle; completed module surfaces own immutable maps."""

    types: Mapping[DeclKey, Type]
    generics: Mapping[DeclKey, GenericTypeDef]
    aliases: Mapping[DeclKey, GenericAliasDef]
    definitions: tuple[TypeDef, ...]
    traits: tuple[TraitDef, ...]
    trait_bindings: tuple[TraitBinding, ...]
    instances: tuple[InstanceDef, ...]
    alias_defs: tuple[AliasDef, ...]


_UNMATERIALIZED_INTERFACE = ModuleTypeInterface(Map(), Map(), Map(), (), (), (), (), ())


# ---------------------------------------------------------------------------
# CheckedModule — output of the type-checking pass
# ---------------------------------------------------------------------------


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class CheckedModule(_Record):
    """Output of the type-checking pass.

    ``resolved``
        The original ``ModuleResolution`` carrying the ``Program`` and scope
        side tables. Field-directed branch references remain immutable,
        scope-created pattern-slot ``BindingRef`` instances; checker selections
        below provide their final meanings without changing scope output.
    ``pattern_classifications``
        Final field-directed classification of bare patterns: ``Pattern.node_id``
        → ``None`` for a binder, or the ``ConstructorRef`` it matches. This is
        the authoritative source for match normalization and lowering.
    ``node_types``
        Maps ``node_id`` → resolved ``Type`` for every expression node that
        was type-checked.  Statement nodes are not entered here.
    ``evidence``
        Maps the node id of each occurrence of a constrained callee → one
        ``EvidenceTerm`` per evidence-taking constraint entry (builtin
        structural traits are erased), in constraint-block order; an entry
        passed with ``::{…}`` is an ``ExplicitEv``. The key is the
        node whose check instantiates the callee's scheme: the call node for a plain
        call or partial application, the name (or ``TypeApply.expr``) for a function
        value, the callee ``FieldAccess`` for a method call, bound method or
        leading-dot section, and the ``Cast`` node for a decoding cast.
    ``warnings``
        Tuple of warning-severity ``Diagnostic`` records collected during the
        pass.  The checker raises on the first *error*; warnings are
        accumulated and returned here.
    ``type_env``
        The complete ``TypeEnvironment`` built during the pass.  It carries the
        full user-declared type namespace (records, enums, aliases, built-in
        exceptions) so downstream consumers (the interpreter) can resolve
        constructors without reconstructing it.  This is the public contract
        for type-namespace access after checking.
    ``interface``
        Owned immutable declarations, captured after headers and bodies finalize.
        Metadata-only replacements and data-only images retain this surface;
        mutating the completed environment cannot rewrite it.
    ``slot_resolution`` / ``slot_constructor_refs``
        Checker-owned, fully dereferenced pattern-slot selections.
        ``binding_for`` and ``constructor_ref_for`` apply them to scope-created
        slot references; consumers must use these accessors for references that
        may be slots.
    ``selected_constructor_refs``
        The constructor the checker selected where it differs from the
        scope-resolved owner (alias spellings, multi-candidate ``is`` tests).
        ``constructor_ref_for`` exposes the selection to lowering without
        rewriting scope's resolution table.
    ``pattern_binding_refs`` / ``pattern_constructor_refs``
        Checker-selected meanings for individual pattern occurrences. They
        preserve scope's immutable candidates while making final selections
        available to later frontend stages. ``pattern_constructor_owners``
        publishes the concrete nominal identity selected for each applied
        constructor pattern because a source-spelling ``ConstructorRef`` can
        name an alias; downstream passes compare this identity
        instead of re-running candidate selection.
    ``method_selections``
        The method selected for each field access that named one; a field
        access absent here selected a field. Lowering consumes these decisions
        rather than repeating member lookup, and reads the selection on a
        call's callee to choose the receiver-first direct call.
    ``explicit_builtin_targets``
        Maps a built-in call's ``Call.node_id`` → the resolved ``Type`` of its
        explicit ``::[T]`` type argument, for every built-in that accepts one
        (``print``, ``render``, ``copy``, ``shallow_copy``, ``ask``,
        ``ask-request``, ``exec``). Omitted entirely when the call has no
        explicit type argument. ``print``/``render`` lowering reads this to
        recover the coercion target their own checked result type discards
        (``unit``/``text``); ``copy``/``shallow_copy`` publish the same type
        here as their checked result in ``node_types``, so either source works
        for them.
    ``constructor_signatures``
        Maps each constructor occurrence's node id → the ``ConstructorSignature`` the checker
        checked it against, instantiated at the occurrence: a named or partial constructor
        call (the call's id), a constructor used as a function value (the reference's id) and
        a record update (its id). Lowering reads field names, types and member schemes here
        instead of re-deriving them.
    ``implied_constraints``
        The hidden evidence entries of the module's generic functions, instances, traits and
        trait members, by declaration id (``typecheck/implied.py``).
    ``published_binding_types``
        This module's exported static ``let``/``var`` binding types, keyed by
        declaration node id (see ``syntax.nodes.static_binding_node_id``). Lets
        a cache hit answer the program-level static-binding pre-pass
        (``typecheck/program.py``) without re-checking the module.
    ``declaration_references`` / ``binding_references`` / ``field_default_references``
        Static reference summaries for functions and instances, static bindings,
        and field defaults (``typecheck/references.py``).
    ``member_evidence_bases``
        Maps the argument of a trait member with constraints of its own → the
        constraint-block entry its own evidence starts at: the size of the
        block the argument was checked under, which the argument's own
        entries extend. Lowering numbers that evidence from here.
    ``host_evidence``
        Maps the node id of each host parameter (the ``def`` parameter or static binding)
        read with a custom ``Parse`` or completed with a custom ``Complete`` → what the host
        uses it with.
    ``program_config_targets``
        Resolved ``@config`` targets, keyed by each entry's key expression node
        id. Lowering reads this instead of re-resolving
        ``resolved.attributes.program_configs``' raw keys.
    """

    resolved: ModuleResolution
    node_types: dict[int, Type]
    warnings: tuple[Diagnostic, ...]
    type_env: TypeEnvironment
    function_signatures: dict[str, FunctionSignature]
    cast_specs: dict[int, CastSpec]
    argument_bindings: ArgumentBindings
    pattern_classifications: dict[int, ConstructorRef | None]
    partial_calls: dict[int, PartialCallSpec]
    published_signatures: dict[int, FunctionSignatureRecord] | None = None
    published_binding_types: dict[int, Type] | None = None
    implied_constraints: dict[int, tuple[ImpliedEv, ...]] = field(default_factory=dict)
    module_id: ModuleId = ENTRY_ID
    source_text: str = ""
    slot_resolution: dict[int, BindingRef] = field(default_factory=dict)
    slot_constructor_refs: dict[int, ConstructorRef] = field(default_factory=dict)
    selected_constructor_refs: dict[int, ConstructorRef] = field(default_factory=dict)
    pattern_binding_refs: dict[int, BindingRef] = field(default_factory=dict)
    pattern_constructor_refs: dict[int, ConstructorRef] = field(default_factory=dict)
    pattern_constructor_owners: dict[int, NominalId] = field(default_factory=dict)
    method_selections: dict[int, MethodDef] = field(default_factory=dict)
    explicit_builtin_targets: dict[int, Type] = field(default_factory=dict)
    constructor_signatures: dict[int, ConstructorSignature] = field(default_factory=dict)
    program_config_targets: dict[int, HostParamKey] = field(default_factory=dict)
    evidence: dict[int, tuple[EvidenceTerm, ...]] = field(default_factory=dict)
    member_evidence_bases: dict[int, int] = field(default_factory=dict)
    host_evidence: dict[int, HostEvidenceTerms] = field(default_factory=dict)
    declaration_references: dict[DeclarationKey, References] = field(default_factory=dict)
    binding_references: dict[StaticBindingKey, References] = field(default_factory=dict)
    field_default_references: dict[FieldDefaultKey, References] = field(default_factory=dict)
    interface: ModuleTypeInterface = _UNMATERIALIZED_INTERFACE

    def __post_init__(self) -> None:
        # Headers and bodies are final; env has its owner before program metadata
        # is attached by replace. Metadata-only replacements retain this surface.
        if self.interface is _UNMATERIALIZED_INTERFACE:
            object.__setattr__(self, "interface", self.type_env.module_interface())

    def binding_for(self, node_id: int) -> BindingRef | None:
        """Return *node_id*'s checked binding, dereferencing a pattern slot."""
        return dereference_slot_binding(
            node_id,
            resolution=self.resolved.resolution,
            slot_resolution=self.slot_resolution,
        )

    def constructor_ref_for(self, node_id: int) -> ConstructorRef | None:
        """Return *node_id*'s scope or checker-selected constructor reference."""
        selected = self.selected_constructor_refs.get(node_id)
        if selected is not None:
            return selected
        return dereference_slot_constructor_ref(
            node_id,
            resolution=self.resolved.resolution,
            constructor_refs=self.resolved.constructor_refs,
            slot_constructor_refs=self.slot_constructor_refs,
        )

    def method_selection_for(self, node_id: int) -> MethodDef | None:
        """Return the method selected for one member-access node, if any."""
        return self.method_selections.get(node_id)

    @property
    def environment_facts(self) -> EnvironmentFacts:
        """This module's own-facts journal, as its image persists it."""
        return self.type_env.own_facts()

    def image(self) -> CheckedModuleImage:
        """Build a data-only image for cache persistence and rehydration.

        Every image field is this module's member of the same name: the
        checked side tables and owned ``interface`` directly, ``environment_facts``
        through the type environment. The three members with no image field —
        ``resolved``, ``type_env``, ``source_text`` — are
        recovered from the current ``ResolvedModule`` on rehydration. Only a
        journaled ``type_env`` (program path) has facts to persist.
        """
        image = object.__new__(CheckedModuleImage)
        image.__setstate__(_member_values(self, CheckedModuleImage.__match_args__))
        return image


def _contains_inference_variables(types: Iterable[Type]) -> bool:
    """Check each immutable type handle once per boundary."""
    checked: dict[int, Type] = {}
    for typ in types:
        key = id(typ)
        if key not in checked:
            checked[key] = typ
            if contains_inference_var(typ):
                return True
    return False


def _assert_checked_types_closed(types: Iterable[Type], *, owner: str) -> None:
    """Reject solver-local types that escape a checked-output boundary."""
    if _contains_inference_variables(types):
        raise AssertionError(f"inference variable leaked from checked output ({owner})")


def assert_checked_output_closed(
    *,
    node_types: Mapping[int, Type],
    evidence: Mapping[int, tuple[EvidenceTerm, ...]],
    function_signatures: Mapping[str, FunctionSignature],
    cast_specs: Mapping[int, CastSpec],
    argument_bindings: ArgumentBindings,
    explicit_builtin_targets: Mapping[int, Type],
    constructor_signatures: Mapping[int, ConstructorSignature],
    owner: str,
) -> None:
    """Assert that all type-bearing checked metadata is concrete or rigid.

    Partial-call routing is deliberately absent: it is syntax-and-binding metadata
    only; its function type is published in ``node_types``.  Rigid declaration
    variables remain valid in generic templates and signatures, while flexible
    ``InferenceVarType`` instances are a compiler invariant failure here.  Purely
    a self-check: it does not seal the type environment (see
    :meth:`TypeEnvironment.seal`, which every caller runs unconditionally at the
    same point regardless of this check).
    """
    _assert_checked_types_closed(
        (
            *node_types.values(),
            *(
                typ
                for terms in evidence.values()
                for term in walk_evidence(terms)
                for typ in _evidence_types(term)
            ),
            *(signature.result for signature in function_signatures.values()),
            *(
                param.type
                for signature in function_signatures.values()
                for param in signature.params
            ),
            *(spec.target_type for spec in cast_specs.values()),
            *(
                param_type
                for param_types in argument_bindings.function_param_types.values()
                for param_type in param_types
            ),
            *explicit_builtin_targets.values(),
            *(typ for signature in constructor_signatures.values() for typ in signature.types()),
        ),
        owner=owner,
    )


def _assert_checked_module_annotations_closed(checked: CheckedModule) -> None:
    """Validate type-bearing annotations independently of environment sealing."""
    assert_checked_output_closed(
        node_types=checked.node_types,
        evidence={
            **checked.evidence,
            **{
                node_id: tuple(entry.evidence for entry in terms.entries())
                for node_id, terms in checked.host_evidence.items()
            },
        },
        function_signatures=checked.function_signatures,
        cast_specs=checked.cast_specs,
        argument_bindings=checked.argument_bindings,
        explicit_builtin_targets=checked.explicit_builtin_targets,
        constructor_signatures=checked.constructor_signatures,
        owner=f"checked module {checked.module_id.path_str()}",
    )


def assert_checked_module_output_closed(checked: CheckedModule) -> None:
    """Assert that one module's own checked output is safe to lower."""
    _assert_checked_module_annotations_closed(checked)
    # The environment's own binding table is not one of the side tables above
    # (it is validated as a whole by ``assert_closed``, independent of which
    # published node/call/signature happens to reference each binding).
    checked.type_env.assert_closed()


def _evidence_types(term: EvidenceTerm) -> tuple[Type, ...]:
    """The types *term* itself holds."""
    if isinstance(term, (DecodableEv, DerivedEv, ParseDefinitionEv, ParseReadingEv, ParseRefEv)):
        return (term.type,)
    return ()


def assert_checked_module_closed(checked: CheckedModule) -> None:
    """Assert that one module's checked output and the shared tables it reads are safe to lower."""
    assert_checked_module_output_closed(checked)
    checked.type_env.assert_shared_tables_closed()


def seal_checked_module(checked: CheckedModule) -> None:
    """Seal fresh module-local output, validating each component once."""
    checked.type_env.seal()
    if self_validation_enabled():
        _assert_checked_module_annotations_closed(checked)


# ---------------------------------------------------------------------------
# TypeEnvironment — mutable state during type checking
# ---------------------------------------------------------------------------


class PublishedModuleSurface(Protocol):
    """Shared surface of ``CheckedModule`` and ``CheckedModuleImage``.

    Exposes a module's published interface, signatures, and static-binding
    types so the whole-program pre-passes (:mod:`agnette.agl.typecheck.program`) —
    ``_build_program_type_table``, ``_build_program_func_sig_table``, and
    ``_build_program_static_binding_table`` — can read a reused module's
    closed type interface, published signatures, and published binding types
    whether it is a live ``CheckedModule`` or a rehydration-ready
    ``CheckedModuleImage``.
    """

    @property
    def interface(self) -> ModuleTypeInterface: ...

    @property
    def published_signatures(self) -> dict[int, FunctionSignatureRecord] | None: ...

    @property
    def published_binding_types(self) -> dict[int, Type] | None: ...

    @property
    def implied_constraints(self) -> dict[int, tuple[ImpliedEv, ...]]: ...


# ---------------------------------------------------------------------------
# EnvironmentFacts — TypeEnvironment's mutation journal
# ---------------------------------------------------------------------------


class EnvironmentFact(_Record):
    """One recorded ``TypeEnvironment`` mutator call, replayable onto another.

    ``_MUTATOR`` names the method the call went to, and a fact's fields are
    that method's arguments spelled with its parameter names, so replaying one
    is a keyword call. The dominant node-indexed facts forward directly to
    avoid reflective argument packing; other specialized replay overrides
    :meth:`apply`.
    """

    __slots__ = ()
    _MUTATOR: ClassVar[str]
    _read_mutator: ClassVar[Callable[[TypeEnvironment], Callable[..., None]]]
    _argument_readers: ClassVar[tuple[tuple[str, attrgetter[object]], ...]]

    def __init_subclass__(cls) -> None:
        super().__init_subclass__()
        # The slots dataclass rebuild binds its final field names here too.
        cls._read_mutator = attrgetter(cls._MUTATOR)
        readers: list[tuple[str, attrgetter[object]]] = []
        for name in cls.__match_args__:
            read: attrgetter[object] = attrgetter(name)
            readers.append((name, read))
        cls._argument_readers = tuple(readers)

    def apply(self, env: TypeEnvironment) -> None:
        """Replay this call on *env*, reading fresh arguments and the current method."""
        cls = type(self)
        cls._read_mutator(env)(**{name: read(self) for name, read in cls._argument_readers})


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class BindingTypeFact(EnvironmentFact):
    """Journaled :meth:`TypeEnvironment.set_binding_type` call."""

    _MUTATOR = "set_binding_type"

    node_id: int
    typ: Type

    def apply(self, env: TypeEnvironment) -> None:
        env.set_binding_type(node_id=self.node_id, typ=self.typ)


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class FunctionSignatureFact(EnvironmentFact):
    """Journaled :meth:`TypeEnvironment.register_function_signature` call."""

    _MUTATOR = "register_function_signature"

    name: str
    sig: FunctionSignature
    scope_path: ScopePath


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class FunctionSignatureByNodeIdFact(EnvironmentFact):
    """Journaled :meth:`TypeEnvironment.register_function_signature_by_node_id` call."""

    _MUTATOR = "register_function_signature_by_node_id"

    node_id: int
    sig: FunctionSignature

    def apply(self, env: TypeEnvironment) -> None:
        env.register_function_signature_by_node_id(node_id=self.node_id, sig=self.sig)


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class TypeFact(EnvironmentFact):
    """Journaled :meth:`TypeEnvironment.register_type` call."""

    _MUTATOR = "register_type"

    name: str
    typ: Type


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class GenericTypeFact(EnvironmentFact):
    """Journaled :meth:`TypeEnvironment.register_generic_type` call."""

    _MUTATOR = "register_generic_type"

    name: str
    gdef: GenericTypeDef


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class AliasFact(EnvironmentFact):
    """Journaled :meth:`TypeEnvironment.register_alias` call."""

    _MUTATOR = "register_alias"

    name: str
    target_expr: TypeExpr
    type_params: tuple[str, ...]
    declaration_span: SourceSpan
    decl_id: int

    def apply(self, env: TypeEnvironment) -> None:
        """Replay the registration, unless it is already in place.

        Structural ``==`` on syntax type nodes: skipping an identical
        registration keeps a frozen alias frozen.
        """
        if env.has_alias_registration(self.name, self.target_expr, self.type_params, self.decl_id):
            return
        super().apply(env)


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class UnregisteredNameFact(EnvironmentFact):
    """Journaled :meth:`TypeEnvironment.unregister_name` call."""

    _MUTATOR = "unregister_name"

    name: str


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class FrozenAliasFact(EnvironmentFact):
    """Journaled :meth:`TypeEnvironment.freeze_alias` call."""

    _MUTATOR = "freeze_alias"

    name: str
    template: Type
    type_params: tuple[str, ...]


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class MethodHeaderFact(EnvironmentFact):
    """Journaled :meth:`TypeEnvironment.register_method_def` call."""

    _MUTATOR = "register_method_def"

    receiver: NominalOwner | TraitType | str
    method: MethodDef


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class TraitFact(EnvironmentFact):
    """Journaled :meth:`TypeEnvironment.register_trait` call."""

    _MUTATOR = "register_trait"

    trait: TraitDef


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class TraitBindingFact(EnvironmentFact):
    """Journaled :meth:`TypeEnvironment.bind_builtin_trait` call."""

    _MUTATOR = "bind_builtin_trait"

    binding: TraitBinding


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class InstanceFact(EnvironmentFact):
    """Journaled :meth:`TypeEnvironment.register_instance` call."""

    _MUTATOR = "register_instance"

    instance: InstanceDef


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class EnvironmentFacts(_Record):
    """Ordered journal of a ``TypeEnvironment``'s journaled mutator calls.

    Data only, so it serializes under the artifact allow-list.
    :meth:`TypeEnvironment.replay` applies each entry in order to reproduce
    the recorded mutations on another environment.

    Two windows record one: a module's header preparation
    (:mod:`agnette.agl.typecheck.program`) and its authoritative body check,
    whose snapshot :meth:`TypeEnvironment.own_facts` publishes as part of a
    :class:`CheckedModuleImage`.
    """

    entries: tuple[EnvironmentFact, ...] = ()


# ---------------------------------------------------------------------------
# CheckedModuleImage — data-only CheckedModule for cache persistence
# ---------------------------------------------------------------------------


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class CheckedModuleImage(_Record):
    """Data-only image of a ``CheckedModule``, ready to persist and rehydrate.

    Every ``CheckedModule`` field except ``resolved``, ``type_env``, and
    ``source_text`` — those are recovered from the current ``ResolvedModule``
    on rehydration — plus ``environment_facts`` (its environment's own-facts
    journal). The owned ``interface`` is retained verbatim.
    Built by :meth:`CheckedModule.image`;
    turned back into an equivalent ``CheckedModule`` by :meth:`rehydrate`.
    Both directions move a field by its name, so every field here names the
    ``CheckedModule`` member it mirrors.
    """

    node_types: dict[int, Type]
    warnings: tuple[Diagnostic, ...]
    function_signatures: dict[str, FunctionSignature]
    cast_specs: dict[int, CastSpec]
    argument_bindings: ArgumentBindings
    pattern_classifications: dict[int, ConstructorRef | None]
    partial_calls: dict[int, PartialCallSpec]
    interface: ModuleTypeInterface
    environment_facts: EnvironmentFacts
    published_signatures: dict[int, FunctionSignatureRecord] | None
    published_binding_types: dict[int, Type] | None
    implied_constraints: dict[int, tuple[ImpliedEv, ...]]
    module_id: ModuleId
    slot_resolution: dict[int, BindingRef]
    slot_constructor_refs: dict[int, ConstructorRef]
    selected_constructor_refs: dict[int, ConstructorRef]
    pattern_binding_refs: dict[int, BindingRef]
    pattern_constructor_refs: dict[int, ConstructorRef]
    pattern_constructor_owners: dict[int, NominalId]
    method_selections: dict[int, MethodDef]
    explicit_builtin_targets: dict[int, Type]
    constructor_signatures: dict[int, ConstructorSignature]
    program_config_targets: dict[int, HostParamKey]
    evidence: dict[int, tuple[EvidenceTerm, ...]]
    member_evidence_bases: dict[int, int]
    host_evidence: dict[int, HostEvidenceTerms]
    declaration_references: dict[DeclarationKey, References]
    binding_references: dict[StaticBindingKey, References]
    field_default_references: dict[FieldDefaultKey, References]

    def rehydrate(self, resolved_module: ResolvedModule, env: TypeEnvironment) -> CheckedModule:
        """Reconstruct an equivalent ``CheckedModule`` over a freshly prepared *env*.

        *env* is a per-module environment the current compilation already
        prepared by the whole-program pre-passes
        (:mod:`agnette.agl.typecheck.program`): its own program-wide headers and
        candidates are seeded, but no journal has started yet. Replaying this
        image's own facts reproduces exactly the mutations the authoritative
        body-check would have made on it, so ``env.own_facts()`` afterward
        equals ``environment_facts`` and a later :meth:`CheckedModule.image`
        of the rehydrated module is complete.
        """
        env.begin_facts()
        env.replay(self.environment_facts)
        env.seal()
        # The live members an image cannot carry; every other field of the
        # rehydrated module is this image's field of the same name.
        live: dict[str, object] = {
            "resolved": resolved_module.resolved,
            "type_env": env,
            "source_text": resolved_module.source_text,
        }
        state: list[object] = []
        for name in CheckedModule.__match_args__:
            if name in live:
                state.append(live[name])
                continue
            retained: object = getattr(self, name)
            state.append(retained)
        module = object.__new__(CheckedModule)
        module.__setstate__(tuple(state))
        return module


@_pickles_by_name
@dataclass(frozen=True, slots=True)
class DeclaredHeaderSeed(_Record):
    """The declared-header tables every module environment in a program starts from.

    The whole-program function-signature pre-pass yields the same declared
    headers for every module, so they are collected once and copied into each
    environment instead of being re-registered per module.
    """

    binding_types: PersistentDict[int, Type]
    signatures: dict[str, FunctionSignature]
    signatures_by_node_id: dict[int, FunctionSignature]


class TopLevelSpelling:
    """Spells declarations, by identity, as a module's top level writes them."""

    __slots__ = ("_speller", "_spelled", "_table")

    def __init__(self, speller: TopLevelSpeller | None, table: TypeTable) -> None:
        self._speller = speller
        self._table = table
        self._spelled: dict[tuple[int, frozenset[str]], str | None] = {}

    def within(self, type_params: frozenset[str] = frozenset()) -> ScopedVar[SiteSpelling]:
        """Spell declarations so while active, with *type_params* in scope shadowing a spelling.

        A declaration the top level cannot name keeps the spelling of a reader of no
        particular module.
        """
        return site_spellings(partial(self._spell, type_params))

    def _spell(self, type_params: frozenset[str], decl_id: int) -> str | None:
        key = (decl_id, type_params)
        if key not in self._spelled:
            declaration = self._table.declaration_by_id(decl_id)
            self._spelled[key] = (
                None
                if self._speller is None or declaration is None
                else self._speller(declaration.declaration_key, type_params)
            )
        return self._spelled[key]


class TypeEnvironment:
    """Mutable type environment used during the type-checking pass.

    Holds the type-declaration namespace (records, enums, exception types, and
    aliases) and a mapping from declaration ``node_id`` → ``Type`` for binding
    resolution during the check pass.

    The ``TypeEnvironment`` is populated by the ``_TypeBuilder`` pre-pass.
    Program checking seeds explicit headers first, then import-SCC candidate
    inference publishes closed unannotated signatures before the main
    ``_Checker`` visitor queries the environment.

    Program context
    ---------------
    When ``program_type_table`` and ``module_id`` are supplied,
    the environment becomes module-aware:

    - ``program_type_table`` maps each ``DeclKey`` ``(ModuleId, scope_path,
      name)`` to the fully-built ``Type`` stamped with its owning
      ``module_id``.  Built once by the program pre-pass; shared (read-only)
      across all per-module envs.
    - ``program_generic_table`` and ``program_alias_table`` carry cross-module
      templates for applied nominal types and parameterized aliases; during
      program type-table construction, ``program_aliases`` lets
      cross-module aliases resolve lazily before their sorted body-resolution turn.
    - ``module_id`` is the owning module of the current env: a selected
      declaration of this module resolves against its own local tables.
    - ``owner_declarations`` is scope's selection for every named type
      expression, caught exception and ``extends`` base, keyed by node id
      (see ``ModuleResolution.owner_declarations``). A named type resolves
      only through it; a bare name scope left unselected is a built-in.
    - ``type_speller`` spells a type as written at a call of this module
      (:meth:`spell_types_at`), and ``top_level_type_speller`` as written at its
      top level (:meth:`module_spelling`); absent, none can be.

    Every environment the checker or match compiler actually queries carries
    these fields. Absent program tables are empty: on the transient,
    shell-collection-only environments the whole-program type pre-pass builds
    in Step A (``typecheck/program.py::_build_program_type_table``) to register
    every module's declaration headers before any body is resolved, and on a
    REPL session's seed environment.
    """

    def __init__(
        self,
        *,
        program_type_table: Mapping[DeclKey, Type] | None = None,
        program_generic_table: Mapping[DeclKey, GenericTypeDef] | None = None,
        program_alias_table: Mapping[DeclKey, GenericAliasDef] | None = None,
        program_aliases: ProgramAliasResolution | None = None,
        module_id: ModuleId = ENTRY_ID,
        type_table: TypeTable | None = None,
        declared_seed: DeclaredHeaderSeed | None = None,
        owner_declarations: Mapping[int, TypeSelection] | None = None,
        type_speller: Speller | None = None,
        top_level_type_speller: TopLevelSpeller | None = None,
        instance_modules: frozenset[ModuleId] | None = None,
    ) -> None:
        # The modules whose instances may select a method or be advised, all when ``None``.
        self.instance_modules = instance_modules
        # Shared nominal type-declaration table (dual-write target alongside
        # ``_types``): defaults to a fresh table seeded with built-in prelude
        # defs; program context passes one shared instance across per-module envs.
        self._type_table: TypeTable = (
            type_table if type_table is not None else create_seeded_type_table()
        )
        # user-declared types (records, enums) — name → Type
        self._types: dict[str, Type] = {}
        # Alias syntax is retained for diagnostics and cycle detection, while the
        # resolved template preserves the nominal identities selected when the
        # alias was declared (including across REPL supersession).
        self._alias_targets: dict[str, TypeExpr] = {}
        self._resolved_aliases: dict[str, GenericAliasDef] = {}
        # Binding node_id → Type (populated as declarations are checked).
        self._binding_types: PersistentDict[int, Type] = (
            PersistentDict() if declared_seed is None else declared_seed.binding_types.fork()
        )
        # Root-scope function signatures by unqualified name for standalone
        # callers; resolved calls use declaration ids.
        self._function_signatures: dict[str, FunctionSignature] = (
            {} if declared_seed is None else dict(declared_seed.signatures)
        )
        # Generic type definitions — name → GenericTypeDef.
        self._generic_types: dict[str, GenericTypeDef] = {}
        # Alias type-params — name → tuple of type-param names.
        self._alias_type_params: dict[str, tuple[str, ...]] = {}
        # Alias declarations — name → the span of the declaration.
        self._alias_spans: dict[str, SourceSpan] = {}
        # Alias declaration identities — name → ``decl_id``.
        self._alias_ids: dict[str, int] = {}
        # Node-id-keyed function signatures — decl_node_id → FunctionSignature.
        # Program environments receive explicit headers from the whole-program
        # pre-pass, then closed unannotated candidates from import-SCC inference,
        # so _check_declared_name_call can look up the correct cross-module callee
        # by globally unique decl_node_id rather than by bare name (which would
        # collide when modules define different same-named functions).
        self._function_signatures_by_node_id: dict[int, FunctionSignature] = (
            {} if declared_seed is None else dict(declared_seed.signatures_by_node_id)
        )
        #: The hidden entries of the declarations checked so far, by declaration id: what a
        #: later REPL entry completes its uses of them with.
        self.implied_constraints: dict[int, tuple[ImpliedEv, ...]] = {}
        # Receiver methods of trait self-members by member node id, each with the signature it
        # was built from: a re-registered signature makes the entry stale.
        self._receiver_methods: dict[int, tuple[FunctionSignature, MethodDef]] = {}
        # Cross-module nominal types; empty outside a module graph.
        self._program_type_table: Mapping[DeclKey, Type] = (
            {} if program_type_table is None else program_type_table
        )
        # Cross-module generic type definitions, for qualified generic constructor calls.
        self._program_generic_table: Mapping[DeclKey, GenericTypeDef] = (
            {} if program_generic_table is None else program_generic_table
        )
        # Cross-module parameterized type aliases.
        self._program_alias_table: Mapping[DeclKey, GenericAliasDef] = (
            {} if program_alias_table is None else program_alias_table
        )
        self._program_aliases: ProgramAliasResolution | None = program_aliases
        self._module_id: ModuleId = module_id
        # Scope's recorded selection for every type name and every
        # ``owner::member`` path (see ``ModuleResolution.owner_declarations``).
        self._owner_declarations: Mapping[int, TypeSelection] = (
            {} if owner_declarations is None else owner_declarations
        )
        self._type_speller = type_speller
        self._top_level_type_speller = top_level_type_speller
        # Mutation journal, recording from begin_facts() until end_facts() takes
        # it; seal() leaves it in place, where no further mutator can reach it,
        # so own_facts() keeps answering from it. rewind_from,
        # restore_binding_types, remove_binding_types and seed_from never run
        # in either window; not journaled.
        # ``_resolve_name_type`` does write ``_resolved_aliases`` directly (a memo
        # re-derivable from ``_alias_targets``) on a query path, but every declared
        # alias is frozen during header preparation, so that write is unreachable
        # once the body-check window opens.
        self._journal: list[EnvironmentFact] = []
        self._journaling = False
        # Declarations whose bare, unapplied reference resolves to an
        # argument-less handle instead of failing (see
        # :meth:`accepting_bare_generics`); empty outside that scope.
        self._bare_generics_accepted: frozenset[int] = frozenset()
        # Built-in exception types are always available.
        for exc_name, exc_type in BUILTIN_EXCEPTIONS.items():
            self._types[exc_name] = exc_type
        # Built-in prelude types (AgL: ShellResult, Agent) are always available.
        self._types.update(BUILTIN_PRELUDE_TYPES)

    def module_interface(self) -> ModuleTypeInterface:
        """Project a fresh owned surface; mutable builders must never memoize it."""

        def own[V](table: Mapping[DeclKey, V]) -> Map[DeclKey, V]:
            return Map((key, value) for key, value in table.items() if key[0] == self._module_id)

        return ModuleTypeInterface(
            own(self._program_type_table),
            own(self._program_generic_table),
            own(self._program_alias_table),
            tuple(td for td in self._type_table.entries() if td.module_id == self._module_id),
            tuple(
                trait for trait in self._type_table.traits() if trait.module_id == self._module_id
            ),
            tuple(
                binding
                for binding in self._type_table.trait_bindings()
                if binding.key[0] == self._module_id
            ),
            tuple(
                instance
                for instance in self._type_table.instances()
                if instance.module_id == self._module_id
            ),
            tuple(
                alias
                for alias in self._type_table.alias_defs()
                if alias.module_id == self._module_id
            ),
        )

    @property
    def type_table(self) -> TypeTable:
        return self._type_table

    # --- Shared type-table registration ---

    def register_method_def(
        self, receiver: NominalOwner | TraitType | str, method: MethodDef
    ) -> None:
        """Publish a resolved method header in the shared table, journaled.

        A built-in receiver is named by its type constructor, a nominal one or a trait
        (for a derived method) by its handle.
        """
        if isinstance(receiver, str):
            self._type_table.register_builtin_method(receiver, method)
        else:
            self._type_table.register_method(receiver, method)
        if self._journaling:
            self._journal.append(MethodHeaderFact(receiver=receiver, method=method))

    def bind_builtin_trait(self, binding: TraitBinding) -> None:
        """Publish a ``builtin trait`` declaration as its host trait's seeded def, journaled."""
        self._type_table.bind_builtin_trait(binding)
        if self._journaling:
            self._journal.append(TraitBindingFact(binding=binding))

    def register_trait(self, trait: TraitDef) -> None:
        """Publish a trait declaration in the shared table, journaled.

        A shell is registered first, then the trait with its supertraits, then with its
        members; registering an identity again replaces it.
        """
        self._type_table.register_trait(trait)
        if self._journaling:
            self._journal.append(TraitFact(trait=trait))

    def register_instance(self, instance: InstanceDef) -> None:
        """Publish an instance header in the shared table, journaled."""
        self._type_table.register_instance(instance)
        if self._journaling:
            self._journal.append(InstanceFact(instance=instance))

    def seal(self) -> None:
        """Seal this environment as checked output by contract.

        Validates the environment when self-validation is enabled. Shared tables
        are not transitively frozen; callers must not mutate sealed own facts.
        No journaled mutator runs afterward, so :meth:`own_facts` stays final.
        Checking is over, so the type spellers, which pin scope data a persisted
        environment must not carry, are released.
        """
        self._type_speller = None
        self._top_level_type_speller = None
        if self_validation_enabled():
            self.assert_closed()

    # --- Mutation journal ---

    def begin_facts(self) -> None:
        """Start recording this environment's mutator calls into a journal."""
        self._journal = []
        self._journaling = True

    def end_facts(self) -> EnvironmentFacts:
        """Close the active journal and return what it recorded.

        The header-preparation window's counterpart to :meth:`seal`, which
        closes the body-check window instead. Leaves the environment mutable
        and ready for a later window.
        """
        facts = EnvironmentFacts(tuple(self._journal))
        self._journal = []
        self._journaling = False
        return facts

    def own_facts(self) -> EnvironmentFacts:
        """Return a snapshot of this environment's own-facts journal.

        Empty for an environment that never journaled (module path, REPL seed).
        """
        return EnvironmentFacts(tuple(self._journal))

    def alias_template(self, name: str, body: Type, type_params: tuple[str, ...]) -> Type:
        """Return *body*, the resolved target of this module's alias *name*, reached through it."""
        scope_path, bare = _split_scoped_type_name(name)
        args = tuple(TypeVarType(param) for param in type_params)
        decl_id = self._alias_ids[name]
        self._type_table.define_alias(decl_id, body, type_params)
        ref = AliasRef(bare, self._module_id, scope_path, decl_id, args)
        return prepend_aliases(body, (ref,))

    def has_alias_registration(
        self, name: str, target_expr: TypeExpr, type_params: tuple[str, ...], decl_id: int
    ) -> bool:
        """Whether *name* is registered as this alias of *target_expr* with *type_params*."""
        return (
            name in self._alias_targets
            and self._alias_targets[name] == target_expr
            and self._alias_type_params.get(name, ()) == type_params
            and self._alias_ids.get(name) == decl_id
        )

    def replay(self, facts: EnvironmentFacts) -> None:
        """Apply *facts* in order through the journaled mutators.

        Recording is suspended while applying; mutators construct facts only
        during recording. An active journal is then extended with *facts*
        verbatim, so a skipped identical alias is kept.
        """
        journaling, self._journaling = self._journaling, False
        try:
            for fact in facts.entries:
                fact.apply(self)
        finally:
            self._journaling = journaling
        if journaling:
            self._journal.extend(facts.entries)

    # --- Type namespace queries ---

    def get_type(self, name: str) -> Type | None:
        return self._types.get(name)

    def nominal_by_declaration(self, module_id: ModuleId, scope_path: ScopePath) -> NominalOwner:
        """Return the handle of a non-generic nominal declaration scope resolved."""
        return self._type_table.named(module_id, scope_path[-1], scope_path[:-1]).handle()

    def resolve_owner_applied_inline_member_type(
        self,
        qualifier: QualifierChain,
        member: str,
        *,
        type_vars: frozenset[str],
        span: SourceSpan | None,
    ) -> RecordType | None:
        """Resolve a member type whose enum owner is applied; a parameterized alias must be."""
        selected = self.select_owner_inline_member(
            qualifier, member, type_vars=type_vars, span=span
        )
        if selected is None:
            return None
        if selected.type_params:
            owner = qualifier.segments[-1].name
            raise AglTypeError(
                f"Parameterized alias '{owner}' takes "
                f"{counted(len(selected.type_params), 'type argument')}; "
                f"use '{owner}[...]::{member}' to select its member.",
                span=span,
            )
        return selected.member

    def select_owner_inline_member(
        self,
        qualifier: QualifierChain,
        member: str,
        *,
        type_vars: frozenset[str],
        span: SourceSpan | None,
    ) -> OwnerMember | None:
        """Select the inline enum member scope recorded *qualifier*'s owner selecting.

        ``Source[T]::Member`` applies ``T`` to ``Source``. An inline member
        captures only the owner parameters used by its fields, so selecting it
        from the instantiated enum yields its concrete record handle directly.
        An alias of an enum is its target, so ``Alias::Member`` selects the
        member of the alias's template, quantified over the alias's own type
        parameters. ``None`` when scope recorded no owner's inline member for
        *qualifier* (:class:`OwnerMemberSelection`), an unapplied enum
        declared directly, or a record's own constructor spelling (no member):
        the member's own declaration then resolves it.
        """
        selection = self._owner_selection(qualifier)
        if selection is None:
            return None
        owner_expr = owner_type_expr(qualifier)
        if isinstance(owner_expr, AppliedT):
            # Scope selected an inline member of this generic owner: an enum's,
            # or a record's own constructor spelling (``Box[int]::Box``).
            owner = self._applied_owner(selection.owner, owner_expr, span, type_vars)
            if isinstance(owner, RecordType):
                return None
            return OwnerMember(self.owner_inline_member(cast(EnumType, owner), member), ())
        module_id, scope_path, name = selection.owner
        template = self.declared_type_template(module_id, name, scope_path=scope_path)
        if isinstance(template.template, RecordType):
            return None
        enum_template = cast(EnumType, template.template)
        if (enum_template.module_id, enum_template.scope_path, enum_template.name) == (
            selection.owner
        ):
            return None
        return OwnerMember(self.owner_inline_member(enum_template, member), template.type_params)

    def owner_inline_member(self, owner: EnumType, member: str) -> RecordType:
        """Return the member *member* selects from enum *owner*'s scope.

        A member *owner* only references (:class:`ReferencedMemberError`) is
        rejected by scope, the one place that decides owner-member selection,
        for every position; a caller here has already passed that check.
        """
        return self.type_table.inline_member(owner, member)

    def register_type(self, name: str, typ: Type) -> None:
        self._types[name] = typ
        if self._journaling:
            self._journal.append(TypeFact(name=name, typ=typ))

    def unregister_name(self, name: str) -> None:
        """Remove a user *name* from the tables that only ever expose ONE definition.

        Used by the type-builder before registering a redeclared name —
        whether it redeclares under a different kind (e.g. a seeded
        ``record R`` redefined as ``type R = int``) or a different shape
        (e.g. ``record R`` redefined with different fields). ``_types``,
        alias targets/params, and generic templates are each keyed by NAME
        alone with exactly one slot per name path, and each answers a "what
        does this name mean right now" question — the newest declaration's
        answer, and nothing else, must ever be reachable through them. A
        redeclaration that does not itself repopulate a slot (e.g. a
        previously generic ``Box`` redeclared as a plain record never writes
        ``_generic_types["Box"]`` again) would otherwise leave the superseded
        declaration's answer live in a table the new one never touches, and
        make ``get_type`` disagree with annotation/constructor resolution.
        Dropping the name from these namespaces before the new declaration is
        registered keeps them consistent with that single-newest-answer rule.

        The shared ``type_table`` is likewise NOT touched here: it is keyed
        by declaration identity, not name, and its own ``register`` call
        retains a superseded declaration under its own identity while
        repointing the name index at the newest one — exactly the behavior
        this method's callers rely on for the identity-keyed table.

        Built-in exception names and built-in prelude type names are never
        removed: they are non-shadowable (rejected earlier by
        ``RESERVED_BUILTIN_TYPE_NAMES``), so the builder never calls this for them,
        but the guard makes the helper safe to call defensively.
        """
        if name in BUILTIN_FALLBACK_TYPE_NAMES:
            return
        self._types.pop(name, None)
        self._alias_targets.pop(name, None)
        self._resolved_aliases.pop(name, None)
        self._generic_types.pop(name, None)
        self._alias_type_params.pop(name, None)
        self._alias_spans.pop(name, None)
        self._alias_ids.pop(name, None)
        if self._journaling:
            self._journal.append(UnregisteredNameFact(name=name))

    def register_alias(
        self,
        name: str,
        target_expr: TypeExpr,
        *,
        type_params: tuple[str, ...] = (),
        declaration_span: SourceSpan,
        decl_id: int,
    ) -> None:
        """Store the raw TypeExpr for *name*; resolved lazily by resolve_type_expr.

        ``type_params`` must be provided for parameterized type aliases (e.g.
        ``type Wrapper[T] = array[T]``); defaults to ``()`` for plain aliases.
        *declaration_span* locates the alias declaration, where a cycle is reported, and
        *decl_id* is its identity.
        """
        self._alias_targets[name] = target_expr
        self._resolved_aliases.pop(name, None)
        self._alias_type_params[name] = type_params
        self._alias_spans[name] = declaration_span
        self._alias_ids[name] = decl_id
        scope_path, bare = _split_scoped_type_name(name)
        self._type_table.register_alias(AliasDef(bare, self._module_id, scope_path, decl_id))
        if self._journaling:
            self._journal.append(
                AliasFact(
                    name=name,
                    target_expr=target_expr,
                    type_params=type_params,
                    declaration_span=declaration_span,
                    decl_id=decl_id,
                )
            )

    def freeze_alias(self, name: str, template: Type, *, type_params: tuple[str, ...] = ()) -> None:
        """Preserve an alias's resolved template under its declaring identities."""
        self._resolved_aliases[name] = GenericAliasDef(type_params=type_params, template=template)
        if self._journaling:
            self._journal.append(
                FrozenAliasFact(name=name, template=template, type_params=type_params)
            )

    # --- Generic type registry ---

    def register_generic_type(self, name: str, gdef: GenericTypeDef) -> None:
        """Register a generic type definition under *name*."""
        self._generic_types[name] = gdef
        if self._journaling:
            self._journal.append(GenericTypeFact(name=name, gdef=gdef))

    def get_generic_type(self, name: str) -> GenericTypeDef | None:
        return self._generic_types.get(name)

    def generic_type_of(self, name: str) -> GenericTypeDef:
        """Return the ``GenericTypeDef`` of a generic declaration this module registered."""
        return self._generic_types[name]

    def get_generic_type_by_declaration(
        self, module_id: ModuleId, scope_path: ScopePath
    ) -> GenericTypeDef | None:
        """Look up a generic declaration by its module and complete scope path."""
        name = "::".join(scope_path)
        if module_id == self._module_id:
            local = self._generic_types.get(name)
            if local is not None:
                return local
        return self._program_generic_table.get((module_id, scope_path[:-1], scope_path[-1]))

    def instantiate_nominal(
        self,
        name: str,
        args: tuple[Type, ...],
        span: SourceSpan | None = None,
    ) -> RecordType | EnumType:
        """Instantiate a generic type named *name* with *args*.

        Returns a ``RecordType``/``EnumType`` handle with ``type_args`` set to
        the supplied arguments; field/variant shapes are resolved later, by
        handle, from the shared ``TypeTable``.

        Raises ``AglTypeError`` for unknown names or arity mismatches.
        The optional *span* is forwarded to the error for source-location reporting.
        """
        gdef = self._generic_types.get(name)
        if gdef is None:
            raise AglTypeError(f"Unknown generic type '{name}'.", span=span)
        return self.instantiate_from_gdef(name, gdef, args, span=span)

    def instantiate_from_gdef(
        self,
        name: str,
        gdef: GenericTypeDef,
        args: tuple[Type, ...],
        span: SourceSpan | None = None,
    ) -> RecordType | EnumType:
        """Instantiate a :class:`GenericTypeDef` with *args*, substituting type parameters.

        Unlike :meth:`instantiate_nominal`, this method accepts a pre-looked-up
        ``GenericTypeDef`` directly, so callers that already have the definition
        (e.g. cross-module generic constructor checks) do not need to register it
        in the own-module ``_generic_types`` table.
        The optional *span* is forwarded to any ``AglTypeError`` raised.
        """
        if len(args) != len(gdef.type_params):
            raise AglTypeError(
                wrong_type_argument_count(f"Type '{name}'", len(gdef.type_params), len(args)) + ".",
                span=span,
            )
        # No field/variant substitution: the result is a bare handle with the
        # supplied type_args; field/variant shapes are looked up by handle in
        # the shared TypeTable (which substitutes type_args into the
        # registered TypeDef's templates on demand). decl_id carries over
        # unchanged: instantiating at different type arguments still names
        # the same declaration.
        template = gdef.template
        if isinstance(template, RecordType):
            return RecordType(
                name=template.name,
                type_args=args,
                module_id=template.module_id,
                scope_path=template.scope_path,
                decl_id=template.decl_id,
            )
        return EnumType(
            name=template.name,
            type_args=args,
            module_id=template.module_id,
            scope_path=template.scope_path,
            decl_id=template.decl_id,
        )

    def instantiate_alias(
        self,
        name: str,
        alias_def: GenericAliasDef,
        args: tuple[Type, ...],
        span: SourceSpan | None = None,
    ) -> Type:
        """Instantiate a resolved parameterized type alias template."""
        from agnette.agl.semantics.types import substitute as _subst

        if len(args) != len(alias_def.type_params):
            raise AglTypeError(
                wrong_type_argument_count(f"Alias '{name}'", len(alias_def.type_params), len(args))
                + ".",
                span=span,
            )
        return _subst(alias_def.template, dict(zip(alias_def.type_params, args)))

    def resolve_selected_type_name(
        self, node_id: int, name: str, *, span: SourceSpan | None
    ) -> Type:
        """Resolve bare type name *name*, written by node *node_id*, to what scope selected.

        For a type name a node carries as text -- a caught exception type
        (``CatchClause``) or an ``extends`` base (``ExceptionDef``) -- which
        scope decides exactly like every other bare type name.
        """
        return self._resolve_selected_type(node_id, None, name, span=span, _resolving=())

    def type_name_declaration(self, type_expr: NameT | AppliedT) -> DeclKey | None:
        """Return the declaration identity scope selected for *type_expr*'s name.

        ``None`` when scope selected none -- a built-in fallback name no
        declaration reaches -- or an owner's inline member, never an alias.
        """
        selection = self._owner_declarations.get(selection_node_id(type_expr))
        return selection.key if isinstance(selection, DeclarationSelection) else None

    def resolve_trait_applications(
        self, spellings: Iterable[NameT | AppliedT], *, type_vars: frozenset[str]
    ) -> tuple[TraitType, ...]:
        """Resolve trait entries and reject duplicates after alias expansion."""
        resolved: dict[TraitType, None] = {}
        for spelling in spellings:
            application = self.resolve_type_expr(spelling, type_vars=type_vars)
            assert isinstance(application, TraitType)  # Scope verifies the target is a trait.
            if application in resolved:
                raise AglTypeError(
                    f"Duplicate trait application '{spelling.name}': '{application!r}' is "
                    "already listed.",
                    span=spelling.span,
                )
            resolved[application] = None
        return tuple(resolved)

    def _selected_key(self, node_id: int) -> DeclKey | None:
        """Return the declaration scope selected under *node_id*, if any.

        An inline member selected through its enum is declared beneath it;
        one an alias projects is resolved through the alias
        (:meth:`select_owner_inline_member`) before its key is read.
        """
        selection = self._owner_declarations.get(node_id)
        if isinstance(selection, OwnerMemberSelection):
            module_id, scope_path, name = selection.owner
            return module_id, (*scope_path, name), selection.member
        return None if selection is None else selection.key

    def _owner_selection(self, qualifier: QualifierChain) -> OwnerMemberSelection | None:
        """Return the owner's inline member scope recorded *qualifier* selecting, if it did."""
        selection = self._owner_declarations.get(qualifier.node_id)
        return selection if isinstance(selection, OwnerMemberSelection) else None

    def owner_type_for_qualifier(
        self,
        qualifier: QualifierChain,
        *,
        span: SourceSpan | None,
        type_vars: frozenset[str] = frozenset(),
    ) -> tuple[Type, tuple[str, ...]] | None:
        """Return the type and open parameters of the owner whose inline member *qualifier* selects.

        Reads the owner scope recorded (:meth:`_owner_selection`): an applied
        owner (``Owner[T]``) is instantiated at its arguments and leaves no
        parameter open; an unapplied owner is its template over its own
        parameters. ``None`` when scope recorded no owner's inline member.
        """
        selection = self._owner_selection(qualifier)
        if selection is None:
            return None
        owner_expr = owner_type_expr(qualifier)
        if isinstance(owner_expr, AppliedT):
            return self._applied_owner(selection.owner, owner_expr, span, type_vars), ()
        module_id, scope_path, name = selection.owner
        template = self.declared_type_template(module_id, name, scope_path=scope_path)
        return template.template, template.type_params

    def _applied_owner(
        self,
        key: DeclKey,
        owner_expr: AppliedT,
        span: SourceSpan | None,
        type_vars: frozenset[str],
    ) -> Type:
        """Instantiate owner *key*, which *owner_expr* spells, at *owner_expr*'s arguments."""
        args = tuple(
            self.resolve_type_expr(arg, span=span, type_vars=type_vars) for arg in owner_expr.args
        )
        return self._resolve_applied_key(key, self._own_type_name(key), owner_expr.name, args, span)

    def spell_types_at(self, types: Iterable[Type], node_id: int) -> dict[int, str] | None:
        """Spell every nominal and trait in *types* as call *node_id* writes it, by identity.

        ``None`` when the site cannot write one, or a part of one that source could not name
        or this table does not declare.
        """
        if self._type_speller is None:
            return None
        spelled: dict[int, str] = {}
        for typ in types:
            for part in iter_displayed_types(typ):
                if (decl_id := spelled_declaration(part)) is None:
                    continue
                # A builtin alias no module declares is spelled by its name everywhere.
                if part.aliases and part.aliases[0].module_id.is_reserved:
                    spelled[decl_id] = part.aliases[0].name
                    continue
                declaration = self._type_table.declaration_by_id(decl_id)
                if declaration is None:
                    return None
                spelling = self._type_speller(declaration.declaration_key, node_id)
                if spelling is None:
                    return None
                spelled[decl_id] = spelling
        return spelled

    def module_spelling(self, type_params: frozenset[str] = frozenset()) -> ScopedVar[SiteSpelling]:
        """Spell types in diagnostics as this module writes them at its top level, while active.

        See :meth:`TopLevelSpelling.within`.
        """
        return TopLevelSpelling(self._top_level_type_speller, self._type_table).within(type_params)

    def with_owner_declarations(self, entries: Mapping[int, TypeSelection]) -> "TypeEnvironment":
        """Return a read-only view of this environment with *entries* merged in.

        A retained environment is built from an earlier entry's own scope
        resolution; an ad-hoc parse resolved separately against it (REPL
        introspection) records its own type names' and qualifiers' selections
        under its own node ids, which this environment does not otherwise hold. The view is
        a shallow copy sharing every other table, for a query that reads
        those identities without retaining them: an ad-hoc parse's node ids
        are not reserved, so merging them into this environment itself could
        collide with a later entry's own.

        Valid only for a sealed *self*: sharing its tables by reference is
        safe only because a sealed environment's tables never mutate again.
        """
        if not entries:
            return self
        derived = copy.copy(self)
        derived._owner_declarations = {**self._owner_declarations, **entries}
        return derived

    @contextmanager
    def accepting_bare_generics(self, decl_ids: frozenset[int]) -> Iterator[None]:
        """Resolve a bare reference to a generic among *decl_ids* to an argument-less handle.

        For the pass that finds which owner parameters an inline enum member
        keeps free: a field naming another member without arguments
        contributes none of them, whatever arity that member has yet to
        settle on.
        """
        previous = self._bare_generics_accepted
        self._bare_generics_accepted = decl_ids
        try:
            yield
        finally:
            self._bare_generics_accepted = previous

    def _bare_generic(
        self, spelling: str, generic: GenericTypeDef, *, span: SourceSpan | None
    ) -> RecordType | EnumType:
        """Resolve an unapplied reference to *generic*: its argument-less handle or an error."""
        template = generic.template
        if template.decl_id in self._bare_generics_accepted:
            return replace(template, type_args=())
        raise UnappliedGenericTypeError(spelling, generic, span=span, type_table=self.type_table)

    def _is_program_alias_key(self, key: DeclKey) -> bool:
        """Whether *key* is a declared alias this program can lazily resolve."""
        return self._program_aliases is not None and key in self._program_aliases.keys

    def _ensure_program_alias_resolved(self, key: DeclKey) -> Type | None:
        """Resolve a program alias lazily while retaining its declaration path."""
        if self._program_aliases is None or not self._is_program_alias_key(key):
            return None
        return self._program_aliases.resolver(key)

    def _resolve_program_key_as_bare_type(
        self, key: DeclKey, exposed_name: str, *, span: SourceSpan | None
    ) -> Type | None:
        """Resolve another module's declaration *key* used as an unapplied type expression."""
        generic = self._program_generic_table.get(key)
        if generic is not None:
            return self._bare_generic(exposed_name, generic, span=span)
        typ = self._program_type_table.get(key)
        if typ is not None:
            return typ
        typ = self._ensure_program_alias_resolved(key)
        if typ is not None:
            return typ
        alias_def = self._program_alias_table.get(key)
        if alias_def is not None and alias_def.type_params:
            raise AglTypeError(
                f"Parameterized alias '{exposed_name}' takes "
                f"{counted(len(alias_def.type_params), 'type argument')}; "
                f"use '{exposed_name}[...]' to apply it.",
                span=span,
            )
        return None

    # --- Function signature table ---

    def register_function_signature(
        self, name: str, sig: FunctionSignature, *, scope_path: ScopePath = ()
    ) -> None:
        """Register a root-scope signature under its unqualified name.

        Non-root registrations (``scope_path`` set) record the fact for replay
        but leave the unqualified-name map alone; resolved calls to a scoped
        function use its declaration id instead.
        """
        if not scope_path:
            self._function_signatures[name] = sig
        if self._journaling:
            self._journal.append(FunctionSignatureFact(name=name, sig=sig, scope_path=scope_path))

    def all_function_signatures(self) -> dict[str, FunctionSignature]:
        return dict(self._function_signatures)

    def register_function_signature_by_node_id(self, node_id: int, sig: FunctionSignature) -> None:
        """Register a function signature keyed by its declaration ``node_id``.

        The program pre-pass seeds explicit signatures into every module env;
        import-SCC inference later publishes each closed candidate into the
        environments that need it. Because ``node_id`` is globally unique,
        signatures from different modules never collide even when their
        functions have the same name.
        """
        self._function_signatures_by_node_id[node_id] = sig
        if self._journaling:
            self._journal.append(FunctionSignatureByNodeIdFact(node_id=node_id, sig=sig))

    def get_function_signature_by_node_id(self, node_id: int) -> FunctionSignature | None:
        """Return the function signature for a callee's declaration ``node_id``.

        Used by ``_check_declared_name_call`` to look up the correct signature
        for a callee by its globally-unique declaration node id, avoiding the
        name collision problem when two modules define same-named functions with
        different signatures.

        In program context, explicit signatures arrive from the whole-program
        pre-pass and closed unannotated candidates arrive from import-SCC
        inference (both via :meth:`register_function_signature_by_node_id`).
        In single-program mode, ``_preregister_funcdef`` seeds both the
        name-keyed and node-id-keyed tables. Returns ``None`` only for
        syntactically impossible cases (for example, a callee declaration that
        failed before registration).
        """
        return self._function_signatures_by_node_id.get(node_id)

    def function_signature_of(self, node_id: int) -> FunctionSignature:
        """Return the signature of a function declaration a checked program resolved to."""
        return self._function_signatures_by_node_id[node_id]

    def member_signature(self, member: TraitMember) -> FunctionSignature:
        """Return the signature of a trait member: its scheme over the trait's parameters."""
        return self._function_signatures_by_node_id[member.decl_node_id]

    def receiver_method(
        self, member: TraitMember, build: Callable[[FunctionSignature], MethodDef]
    ) -> MethodDef:
        """Return the method *build* derives from *member*'s signature, built once per signature."""
        signature = self.member_signature(member)
        cached = self._receiver_methods.get(member.decl_node_id)
        if cached is not None and cached[0] is signature:
            return cached[1]
        method = build(signature)
        self._receiver_methods[member.decl_node_id] = (signature, method)
        return method

    # --- Binding type table ---

    def set_binding_type(self, node_id: int, typ: Type) -> None:
        self._binding_types[node_id] = typ
        if self._journaling:
            self._journal.append(BindingTypeFact(node_id=node_id, typ=typ))

    def snapshot_binding_types(self) -> PersistentDict[int, Type]:
        """Return a restorable snapshot of transient binding-type metadata."""
        return self._binding_types.fork()

    def restore_binding_types(self, snapshot: PersistentDict[int, Type]) -> None:
        """Restore binding metadata after a disposable checking session."""
        self._binding_types = snapshot

    def get_binding_type(self, node_id: int) -> Type | None:
        return self._binding_types.get(node_id)

    def binding_type_of(self, node_id: int) -> Type:
        """Return the type of a binding declaration a checked program resolved to."""
        return self._binding_types[node_id]

    def remove_binding_types(self, node_ids: Iterable[int]) -> None:
        """Forget binding-type metadata for the given declaration node ids."""
        for node_id in node_ids:
            self._binding_types.pop(node_id, None)
            self._function_signatures_by_node_id.pop(node_id, None)

    def assert_closed(self) -> None:
        """Assert that this env's module-local metadata has no solver variables.

        Rigid ``TypeVarType`` nodes are valid inside persisted rank-1 schemes;
        flexible ``InferenceVarType`` nodes are owned by an expression region
        and must be finalized before an environment is seeded or retained.

        Only per-module state is walked here.  The whole-program tables that every
        module env of a graph shares (the ``TypeTable`` and the ``_graph_*``
        maps) are validated once per program by :meth:`assert_shared_tables_closed`
        rather than redundantly on every per-module seal.
        """
        types: list[Type] = [
            *self._types.values(),
            *self._binding_types.changed_values(),
            *(param.type for sig in self._function_signatures.values() for param in sig.params),
            *(sig.result for sig in self._function_signatures.values()),
            *(
                param.type
                for sig in self._function_signatures_by_node_id.values()
                for param in sig.params
            ),
            *(sig.result for sig in self._function_signatures_by_node_id.values()),
            *(generic.template for generic in self._generic_types.values()),
        ]
        if _contains_inference_variables(types):
            raise AssertionError("inference variable leaked into a persistent type environment")

    def assert_shared_tables_closed(self) -> None:
        """Assert the whole-program tables shared across module envs are closed.

        The ``TypeTable`` and the cross-module ``_graph_*`` maps are the same
        instances on every module env of a graph, so they are validated once per
        program (or once per single-module program) instead of on every seal.  The
        program type table itself is validated by the caller from the authoritative
        :class:`CheckedProgram` field, so it is not re-walked here.
        """
        types: list[Type] = [
            *(alias.template for alias in self._program_alias_table.values()),
            *(generic.template for generic in self._program_generic_table.values()),
            *(
                field_type
                for typedef in self._type_table.entries()
                for _, field_type in typedef.fields
            ),
        ]
        if _contains_inference_variables(types):
            raise AssertionError("inference variable leaked into a persistent type environment")

    def resolve_binding(self, ref: BindingRef) -> Type | None:
        """Return the declared type for a ``BindingRef``."""
        return self._binding_types.get(ref.decl_node_id)

    # --- Type expression resolution ---

    def _own_type_name(self, key: DeclKey) -> str | None:
        """Return the name this module's own type namespace stores *key* under, if it does.

        ``None`` for another module's declaration, and for one of this
        module's own the program tables alone carry.
        """
        module_id, scope_path, name = key
        local_name = _join_scoped_type_name(scope_path, name)
        if module_id == self._module_id and (
            local_name in self._types
            or local_name in self._generic_types
            or local_name in self._alias_targets
        ):
            return local_name
        return None

    def _local_type_name(self, name: str, key: DeclKey | None) -> str | None:
        """Return the stored name a type name selecting *key* resolves through here, if any.

        This module's own declaration's stored name (:meth:`_own_type_name`);
        for a name scope selected no declaration for, the built-in type name
        *name* -- the only names scope leaves unselected, always bare. ``None``
        for a declaration only the program tables carry.
        """
        return name if key is None else self._own_type_name(key)

    def _resolve_selected_type(
        self,
        node_id: int,
        qualifier: QualifierChain | None,
        name: str,
        *,
        span: SourceSpan | None,
        _resolving: tuple[str, ...],
        type_vars: frozenset[str] = frozenset(),
    ) -> Type:
        """Resolve the unapplied type name ``qualifier::name`` to what scope selected for it.

        Scope records every type name it selects under *node_id*
        (``ModuleResolution.owner_declarations``); this module's own
        declaration resolves through its stored name, any other through the
        program tables.
        """
        key = self._selected_key(node_id)
        local_name = self._local_type_name(name, key)
        rendered = render_qualified_name(qualifier, name)
        trait = self._selected_trait(key)
        if trait is not None:
            return self._trait_type(trait, (), rendered, span)
        if local_name is not None:
            return self._resolve_name_type(
                local_name, rendered, span=span, _resolving=_resolving, type_vars=type_vars
            )
        resolved = (
            None
            if key is None
            else self._resolve_program_key_as_bare_type(key, rendered, span=span)
        )
        if resolved is None:
            raise AglTypeError(f"'{rendered}' does not name a type.", span=span)
        return resolved

    def _selected_trait(self, key: DeclKey | None) -> TraitDef | None:
        """The trait declared at *key*, if scope selected one."""
        return None if key is None else self._type_table.trait_named(key)

    @staticmethod
    def _trait_type(
        trait: TraitDef, args: tuple[Type, ...], rendered: str, span: SourceSpan | None
    ) -> TraitType:
        """Return *trait* applied to *args*, which must supply every parameter."""
        if len(args) != len(trait.type_params):
            raise AglTypeError(
                wrong_type_argument_count(f"Trait '{rendered}'", len(trait.type_params), len(args))
                + ".",
                span=span,
            )
        return trait.handle(args)

    def _resolve_applied_key(
        self,
        key: DeclKey | None,
        local_name: str | None,
        rendered: str,
        args: tuple[Type, ...],
        span: SourceSpan | None,
        *,
        body_span: SourceSpan | None = None,
        resolving: tuple[str, ...] = (),
        type_vars: frozenset[str] = frozenset(),
    ) -> Type:
        """Apply *args* to the declaration a type name selects: *key*, stored as *local_name*.

        *local_name* is this module's own stored name for it (see
        :meth:`_local_type_name`); otherwise *key* is read from the program
        tables.
        """
        trait = self._selected_trait(key)
        if trait is not None:
            return self._trait_type(trait, args, rendered, span)
        if local_name is not None:
            return self._resolve_local_applied_type(
                local_name,
                args,
                span,
                body_span=body_span,
                resolving=resolving,
                type_vars=type_vars,
            )
        # No *local_name* means scope selected *key*, a declaration of the
        # program tables: generic, an alias, or a type taking no arguments.
        selected = cast(DeclKey, key)
        generic = self._program_generic_table.get(selected)
        if generic is not None:
            return self.instantiate_from_gdef(selected[2], generic, args, span=span)
        self._ensure_program_alias_resolved(selected)
        alias = self._program_alias_table.get(selected)
        if alias is not None:
            return self.instantiate_alias(selected[2], alias, args, span=span)
        raise AglTypeError(f"Type '{rendered}' does not take type arguments.", span=span)

    def _resolve_local_applied_type(
        self,
        name: str,
        args: tuple[Type, ...],
        span: SourceSpan | None,
        *,
        body_span: SourceSpan | None,
        resolving: tuple[str, ...],
        type_vars: frozenset[str],
    ) -> Type:
        """Apply *args* to *name*, a type this module's own namespace stores."""
        gdef = self._generic_types.get(name)
        if gdef is not None:
            return self.instantiate_nominal(name, args, span=span)
        alias_def = self._resolved_aliases.get(name)
        if alias_def is not None:
            return self.instantiate_alias(name, alias_def, args, span=span)
        alias_expr = self._alias_targets.get(name)
        if alias_expr is not None:
            return self._instantiate_local_alias(
                name,
                alias_expr,
                args,
                span,
                body_span=body_span,
                resolving=resolving,
                type_vars=type_vars,
            )
        raise AglTypeError(f"Type '{name}' does not take type arguments.", span=span)

    def _alias_cycle(self, name: str, resolving: tuple[str, ...]) -> AglTypeError:
        """The error for re-entering alias *name* while resolving *resolving*, outermost first."""
        return alias_cycle_error(
            AglTypeError,
            (
                CycleAlias(
                    (self._alias_spans[alias].start_offset,), alias, self._alias_spans[alias]
                )
                for alias in resolving[resolving.index(name) :]
            ),
        )

    def _instantiate_local_alias(
        self,
        name: str,
        alias_expr: TypeExpr,
        args: tuple[Type, ...],
        span: SourceSpan | None,
        *,
        body_span: SourceSpan | None = None,
        resolving: tuple[str, ...] = (),
        type_vars: frozenset[str] = frozenset(),
    ) -> Type:
        """Instantiate the root-stored alias *name*, whose target is *alias_expr*."""
        if name in resolving:
            raise self._alias_cycle(name, resolving)
        alias_params = self._alias_type_params.get(name, ())
        if len(args) != len(alias_params):
            raise AglTypeError(
                wrong_type_argument_count(f"Alias '{name}'", len(alias_params), len(args)) + ".",
                span=span,
            )
        body_type = self.resolve_type_expr(
            alias_expr,
            span=body_span,
            _resolving=(*resolving, name),
            type_vars=type_vars | frozenset(alias_params),
        )
        template = self.alias_template(name, body_type, alias_params)
        return self.instantiate_alias(
            name,
            GenericAliasDef(type_params=alias_params, template=template),
            args,
            span=span,
        )

    def resolve_type_expr(
        self,
        type_expr: object,
        *,
        span: SourceSpan | None = None,
        _resolving: tuple[str, ...] = (),
        type_vars: frozenset[str] = frozenset(),
    ) -> Type:
        """Resolve a ``TypeExpr`` AST node to a semantic ``Type``.

        Aliases are resolved transitively; cycles are detected and reported
        as ``AglTypeError``.

        Parameters
        ----------
        type_expr:
            A ``TypeExpr`` node from ``agnette.agl.syntax.types``.
        span:
            Override span for error messages (defaults to the node's span).
        _resolving:
            Internal: the alias names currently being resolved, outermost first
            (cycle detection).
        type_vars:
            Names in scope as rigid type variables. A bare ``NameT`` in this set
            resolves to a ``TypeVarType`` unless scope selected a declaration
            (for example, in a constraint entry).
        """
        from agnette.agl.syntax.types import (
            AppliedT,
            ArrayT,
            BoolT,
            DecimalT,
            DictT,
            FuncT,
            IntT,
            JsonT,
            NameT,
            TextT,
            UnitT,
        )

        if isinstance(type_expr, (NameT, AppliedT)) and type_expr.qualifier is not None:
            for segment in type_expr.qualifier.segments:
                for type_arg in segment.type_args or ():
                    self.resolve_type_expr(type_arg, _resolving=_resolving, type_vars=type_vars)

        if isinstance(type_expr, TextT):
            return TextType()
        if isinstance(type_expr, JsonT):
            return JsonType()
        if isinstance(type_expr, BoolT):
            return BoolType()
        if isinstance(type_expr, IntT):
            return IntType()
        if isinstance(type_expr, DecimalT):
            return DecimalType()
        if isinstance(type_expr, UnitT):
            return UnitType()
        if isinstance(type_expr, FuncT):
            params = tuple(
                self.resolve_type_expr(p, _resolving=_resolving, type_vars=type_vars)
                for p in type_expr.params
            )
            result = self.resolve_type_expr(
                type_expr.result, _resolving=_resolving, type_vars=type_vars
            )
            return FunctionType(params=params, result=result)
        if isinstance(type_expr, ArrayT):
            elem = self.resolve_type_expr(
                type_expr.elem, _resolving=_resolving, type_vars=type_vars
            )
            return ArrayType(elem=elem)
        if isinstance(type_expr, DictT):
            key = self.resolve_type_expr(type_expr.key, _resolving=_resolving, type_vars=type_vars)
            val = self.resolve_type_expr(
                type_expr.value, _resolving=_resolving, type_vars=type_vars
            )
            return DictType(key=key, value=val)
        if isinstance(type_expr, NameT):
            eff_span = span if span is not None else type_expr.span
            if type_expr.qualifier is not None:
                owner_member = self.resolve_owner_applied_inline_member_type(
                    type_expr.qualifier,
                    type_expr.name,
                    type_vars=type_vars,
                    span=eff_span,
                )
                if owner_member is not None:
                    return owner_member
            elif type_expr.name in type_vars and type_expr.node_id not in self._owner_declarations:
                return TypeVarType(type_expr.name)
            return self._resolve_selected_type(
                selection_node_id(type_expr),
                type_expr.qualifier,
                type_expr.name,
                span=eff_span,
                _resolving=_resolving,
                type_vars=type_vars,
            )
        if isinstance(type_expr, AppliedT):
            eff_span = span if span is not None else type_expr.span
            qualifier = type_expr.qualifier
            owner_member = (
                None
                if qualifier is None
                else self.resolve_owner_applied_inline_member_type(
                    qualifier, type_expr.name, type_vars=type_vars, span=eff_span
                )
            )
            resolved_args = tuple(
                self.resolve_type_expr(a, span=None, _resolving=_resolving, type_vars=type_vars)
                for a in type_expr.args
            )
            rendered = render_qualified_name(qualifier, type_expr.name)
            if owner_member is not None:
                raise AglTypeError(
                    f"Type '{rendered}' does not take type arguments.", span=eff_span
                )
            selected = self._selected_key(selection_node_id(type_expr))
            return self._resolve_applied_key(
                selected,
                self._local_type_name(type_expr.name, selected),
                rendered,
                resolved_args,
                eff_span,
                body_span=span,
                resolving=_resolving,
                type_vars=type_vars,
            )
        raise AglTypeError(
            f"Unknown type expression: {type_expr!r}",
            span=span,
        )

    def _resolve_name_type(
        self,
        name: str,
        spelling: str,
        *,
        span: SourceSpan | None,
        _resolving: tuple[str, ...],
        type_vars: frozenset[str] = frozenset(),
    ) -> Type:
        """Resolve *name*, a type this module stores, written *spelling* and used unapplied."""
        # Reject a bare reference to a generic type that requires type arguments.
        gdef = self._generic_types.get(name)
        if gdef is not None and len(gdef.type_params) > 0:
            return self._bare_generic(spelling, gdef, span=span)
        # Reject a bare reference to a parameterized alias.
        alias_params = self._alias_type_params.get(name, ())
        if name in self._alias_targets and len(alias_params) > 0:
            raise AglTypeError(
                f"Parameterized alias '{spelling}' takes "
                f"{counted(len(alias_params), 'type argument')}; "
                f"use '{spelling}[...]' to apply it.",
                span=span,
            )
        # Check aliases through their declaration-time resolved templates.
        alias_def = self._resolved_aliases.get(name)
        if alias_def is not None:
            return self.instantiate_alias(name, alias_def, (), span=span)
        if name in self._alias_targets:
            if name in _resolving:
                raise self._alias_cycle(name, _resolving)
            target_expr = self._alias_targets[name]
            target = self.resolve_type_expr(
                target_expr,
                span=span,
                _resolving=(*_resolving, name),
                type_vars=type_vars,
            )
            target = self.alias_template(name, target, ())
            self._resolved_aliases[name] = GenericAliasDef(type_params=(), template=target)
            return target
        # Direct named type (record, enum, exception, prelude).
        typ = self._types.get(name)
        if typ is not None:
            return typ
        return BUILTIN_ALIAS_TYPES[name]

    def non_builtin_type_items(self) -> list[tuple[str, Type]]:
        """Return source-owned ``(name, type)`` pairs from the type namespace.

        Used by the program pre-pass to collect type shells into the shared
        ``program_type_table`` without accessing the private ``_types`` dict.
        Canonical fallback bindings are excluded, while a parsed ``builtin``
        declaration of the same reserved name is included like any other
        source declaration.
        """
        return [
            (name, typ)
            for name, typ in self._types.items()
            if name not in BUILTIN_FALLBACK_TYPE_NAMES or _is_own_builtin_declaration(name, typ)
        ]

    def all_declared_type_names(self) -> frozenset[str]:
        """Return the full declared type-name set for type-namespace enumeration.

        Combines registered nominal types (records, enums, exceptions, and
        built-ins) with registered alias names and generic templates.
        """
        return (
            frozenset(self._types) | frozenset(self._alias_targets) | frozenset(self._generic_types)
        )

    def declared_type_template(
        self, module_id: ModuleId, name: str, *, scope_path: ScopePath = ()
    ) -> TypeTemplate:
        """Return the template of a declared source type, forcing a lazy program alias first."""
        key = (module_id, scope_path, name)
        self._ensure_program_alias_resolved(key)
        if self._in_program_type_tables(key):
            return self._program_table_template(key)
        return self._own_local_template(_join_scoped_type_name(scope_path, name))

    def _in_program_type_tables(self, key: DeclKey) -> bool:
        return (
            key in self._program_alias_table
            or key in self._program_generic_table
            or key in self._program_type_table
        )

    def _program_table_template(self, key: DeclKey) -> TypeTemplate:
        """Return the template of *key*, an entry of the program type tables."""
        alias_def = self._program_alias_table.get(key)
        if alias_def is not None:
            return TypeTemplate(alias_def.template, alias_def.type_params)
        generic_def = self._program_generic_table.get(key)
        if generic_def is not None:
            return TypeTemplate(generic_def.template, generic_def.type_params)
        return TypeTemplate(self._program_type_table[key])

    def _own_local_template(self, local_name: str) -> TypeTemplate:
        """Return the template of *local_name*, a type this module declares locally."""
        local_generic = self._generic_types.get(local_name)
        if local_generic is not None:
            return TypeTemplate(local_generic.template, local_generic.type_params)
        if local_name in self._resolved_aliases or local_name in self._alias_targets:
            return self._own_alias_template(local_name)
        return TypeTemplate(self._types[local_name])

    def _own_alias_template(self, local_name: str) -> TypeTemplate:
        """Return the template of this module's alias *local_name* over its parameters."""
        alias_def = self._resolved_aliases.get(local_name)
        if alias_def is not None:
            return TypeTemplate(alias_def.template, alias_def.type_params)
        type_params = self._alias_type_params.get(local_name, ())
        template = self.resolve_type_expr(
            self._alias_targets[local_name],
            _resolving=(local_name,),
            type_vars=frozenset(type_params),
        )
        return TypeTemplate(self.alias_template(local_name, template, type_params), type_params)

    def get_generic_type_from_module(
        self, module_id: ModuleId, name: str, *, scope_path: ScopePath = ()
    ) -> GenericTypeDef | None:
        """Look up a cross-module ``GenericTypeDef`` by structured owner identity."""
        return self._program_generic_table.get((module_id, scope_path, name))

    def all_generic_types(self) -> dict[str, GenericTypeDef]:
        return self._generic_types

    # --- Seeding support ---

    def seed_from(
        self,
        other: TypeEnvironment,
        *,
        merge_type_table: bool = True,
        retired_member_scopes: frozenset[ScopePath] = frozenset(),
    ) -> None:
        """Copy *other*'s user-declared types, aliases, and binding types in.

        Used to pre-populate a fresh environment with a session's accumulated
        state before checking a new entry.  Built-in exception types and
        built-in prelude types are already present in every fresh environment
        and are not copied from the source -- UNLESS *other*'s own binding for
        one is a program's own ``builtin`` declaration rather than the
        canonical one (:func:`_is_own_builtin_declaration`), which must carry
        forward exactly like any other declared name so a later entry's
        ``catch``/host-call resolution keeps agreeing with the identity the
        host has been minting since the declaring entry.  Binding types are
        keyed by globally-unique ``decl_node_id`` so they never collide across
        entries.

        Also merges *other*'s ``type_table`` entries in, unless
        *merge_type_table* is ``False``: *other* is treated as authoritative,
        so an entry under a key already present in this environment's table
        is overwritten (last-write-wins). For names present in *other*'s type
        namespace, stale metadata in this environment is cleared before
        copying so cross-kind REPL redefinitions do not leave old
        generic/constructor/alias tables behind. See :meth:`TypeTable.merge_from`.

        *merge_type_table* is ``False`` for a caller whose ``_type_table``
        already holds *other*'s table: *other*'s table was merged into it when
        the program type table was built, and this entry's own declarations
        were registered on top. Merging *other*'s table (a snapshot from
        before this entry) again would hand a name this entry redeclared back
        to its superseded owner; every other table this method copies is
        per-environment state the caller still needs.

        *retired_member_scopes* names the inline enum member scopes this
        entry's own redeclarations retire (see
        :func:`~agnette.agl.scope.type_owners.retired_member_scopes`, the same set
        scope excludes from what it retains). A name beneath one is never
        copied in, so the entry's own type-position checks agree with scope's
        value/pattern/``is`` positions from the start, instead of only once a
        later entry's promotion unregisters it.
        """

        def retired(name: str) -> bool:
            return bool(retired_member_scopes) and beneath(
                tuple(name.split("::")), retired_member_scopes
            )

        def kept[V](items: Mapping[str, V]) -> dict[str, V]:
            return {name: value for name, value in items.items() if not retired(name)}

        incoming_type_names = {
            name
            for name in (
                {name for name in other._types if name not in BUILTIN_FALLBACK_TYPE_NAMES}
                | set(other._alias_targets)
                | set(other._generic_types)
                | set(other._alias_type_params)
            )
            if not retired(name)
        }
        for name in incoming_type_names:
            self.unregister_name(name)
        if merge_type_table:
            self._type_table.merge_from(other._type_table)
        self._types.update(kept(dict(other.non_builtin_type_items())))
        self._alias_targets.update(kept(other._alias_targets))
        self._resolved_aliases.update(kept(other._resolved_aliases))
        self._binding_types = other._binding_types.fork()
        self._function_signatures.update(other._function_signatures)
        self._generic_types.update(kept(other._generic_types))
        self._alias_type_params.update(kept(other._alias_type_params))
        self._alias_spans.update(kept(other._alias_spans))
        self._alias_ids.update(kept(other._alias_ids))
        self._function_signatures_by_node_id.update(other._function_signatures_by_node_id)
        self.implied_constraints.update(other.implied_constraints)

    def rewind_from(
        self,
        previous: TypeEnvironment,
        *,
        type_names: Iterable[str],
        binding_node_ids: Iterable[int],
        functions: Mapping[int, str],
        instance_keys: frozenset[DeclKey] = frozenset(),
    ) -> None:
        """Undo what an incremental entry's UNPROMOTED declarations wrote, restoring *previous*.

        Checking an entry builds metadata for every declaration in it, but a
        runtime failure promotes only the declarations before the failure.
        This takes the forms a declaration reaches this environment
        under — a type or trait name, a value binding's node id, a function's
        node id and name, and the key of an instance — and, for each, drops what the checked entry
        registered and puts back the definition *previous* held. The
        seed-forward counterpart is :meth:`seed_from`; a table added here
        later is rewound only once this method rewinds it.

        *type_names* normally comes from the entry's OWN declarations. A
        failed enum redeclaration also adds previously retained inline-member
        names whose namespace metadata the new enum cleared, so those
        survivors are restored in the same pass. A reserved built-in
        exception/prelude name can appear only when this entry itself wrote a
        ``builtin`` declaration of that name — the reserved names are
        non-shadowable other than by one — and is rolled back like any other
        unpromoted declaration, unlike in :meth:`seed_from`, which instead has
        to tell a program's own carried-forward declaration apart from the
        canonical default it must not clobber.

        The shared ``type_table`` is keyed by declaration identity, not name,
        so an unpromoted declaration stays registered under its own identity
        exactly as a superseded one does — the link image derives its nominal
        descriptors from this table on every lowering and needs the entry to
        correct the descriptor the failed entry already linked. What does need
        saying is that the declaration never took effect
        (:meth:`TypeTable.rewind_name_from`): unlike a superseded declaration, whose
        surviving values keep its members meaningful, an unpromoted one must
        answer no whole-table query about what the session declares. The
        previous declaration's own identity, methods, and base chain were
        never touched by the redeclaration, so restoring it is just
        reclaiming its name.

        Node ids are globally unique, so a binding normally has nothing to put
        back. Functions carry both forms because their convenient name-keyed
        signature table is not keyed by declaration id, while their methods
        are.

        *previous* is read while this environment is written, so it must be a
        separate environment with its own ``type_table`` -- the caller's
        accumulated state itself, since a fresh environment already seeds
        every reserved name and a copy of it would answer identically.
        """
        for name in type_names:
            self.unregister_name(name)
            scope_path, declared_name = _split_scoped_type_name(name)
            self._type_table.rewind_name_from(
                previous._type_table, (self._module_id, scope_path, declared_name)
            )
            if name in previous._types:
                self._types[name] = previous._types[name]
            if name in previous._alias_targets:
                self._alias_targets[name] = previous._alias_targets[name]
            if name in previous._resolved_aliases:
                self._resolved_aliases[name] = previous._resolved_aliases[name]
            if name in previous._generic_types:
                self._generic_types[name] = previous._generic_types[name]
            if name in previous._alias_type_params:
                self._alias_type_params[name] = previous._alias_type_params[name]
            if name in previous._alias_spans:
                self._alias_spans[name] = previous._alias_spans[name]
            if name in previous._alias_ids:
                self._alias_ids[name] = previous._alias_ids[name]
        node_id_set = set(binding_node_ids)
        self.remove_binding_types(node_id_set)
        for node_id in node_id_set:
            binding_type = previous._binding_types.get(node_id)
            if binding_type is not None:
                self._binding_types[node_id] = binding_type
            signature = previous._function_signatures_by_node_id.get(node_id)
            if signature is not None:
                self._function_signatures_by_node_id[node_id] = signature
        for function_name in functions.values():
            self._function_signatures.pop(function_name, None)
            function_signature = previous._function_signatures.get(function_name)
            if function_signature is not None:
                self._function_signatures[function_name] = function_signature
        self._type_table.rewind_methods_from(previous._type_table, functions.keys())
        self._type_table.rewind_instances_from(previous._type_table, instance_keys, heads_overlap)
