"""Program-level type-checking pass for the AgL module system.

``check_program(resolved)`` runs the full type-checking pass
over a :class:`~agnette.agl.scope.program.ResolvedProgram`, producing a
:class:`CheckedProgram`.

Algorithm
---------
1. **Program type pre-pass** — collect ALL public type declarations across every
   module and resolve their bodies (stamping each
   ``RecordType``/``EnumType``/``ExceptionType`` handle with the owning
   ``ModuleId``), building the shared ``program_type_table``.
   ``RecordType``/``EnumType``/``ExceptionType`` carry no field/variant data
   of their own (their shapes live in the shared ``TypeTable``), so a
   reference to another module's type is a valid handle whether or not that
   type's own body has been resolved yet — body resolution is therefore
   order-free.

   The pre-pass is genuinely whole-program two-phase:

   a. **Headers** — every declared name's handle (or, for a generic
      declaration, its ``GenericTypeDef``) is registered into the shared
      ``program_type_table`` first; type aliases are registered as lazy program
      alias keys because aliases have no handle shell.
   b. **Bodies, order-free** — each declaration's body (field/variant type
      expressions) is resolved in a fixed deterministic order (sorted by
      ``(ModuleId.segments, name)``), with no dependency-ordering
      constraint — nominal cycles (same-module, mutual, or spanning any
      number of modules) are legal, since every nominal reference resolves to
      a handle regardless of build order; alias references resolve lazily and
      still reject alias cycles.
   c. **Inhabitation** — once every body is resolved, the whole-program
      inhabitation fixpoint
      (:func:`~agnette.agl.semantics.analyses.compute_uninhabited`) rejects the
      first declaration (across the whole program) that has no finite value.
      This is the only inhabitation check the pipeline runs; the per-module
      ``_TypeBuilder`` pass that resolves each declaration's body never
      repeats it.

2. **Program function headers** — resolve parameter and explicit return
   annotations for top-level ``FuncDef`` declarations in every module,
   producing a declaration-node-id-keyed signature table.

3. **Module headers and static bindings** — finalize every module's record,
   enum, and exception bodies and pre-register function and instance headers
   (:func:`~agnette.agl.typecheck.checker.prepare_module_headers`), then resolve
   every module's exported static ``let``/``var`` binding type: an annotated
   binding resolves its annotation, an unannotated one is typed from its
   constant initializer (a static-root binding in an importable module already
   requires one). Running this after headers, not before, keeps a binding's
   own diagnostic from preempting a type declaration's; running it before
   candidate inference means a published binding type never depends on an
   inferred function signature. A module served from the artifact cache
   supplies its published binding types directly, skipping the recheck.
   Every resulting binding and builtin-var type is seeded into every module's
   environment for cross-module references.

4. **Import-SCC candidate inference** — consume the loader's graph SCCs in
   reverse topological order. Ordinary dependency SCCs publish their closed
   signatures before their importers are considered. Each candidate function
   dependency SCC publishes only closed unannotated signatures; one resulting
   cycle builds a single cross-module function graph.

5. **Authoritative per-module type-check** — after every signature is concrete,
   recheck each module body with its module-aware
   :class:`~agnette.agl.typecheck.env.TypeEnvironment`. This pass alone publishes
   checked node types, calls, contracts, bindings, and warnings. Each module's
   environment starts its own-facts journal
   (:meth:`~agnette.agl.typecheck.env.TypeEnvironment.begin_facts`)
   immediately before this recheck, once phases 1-4 are done mutating it, so
   the journal records exactly this recheck's mutations
   (:class:`~agnette.agl.typecheck.env.CheckedModuleImage`). Consequently, an
   unannotated static binding's own type error surfaces before its module's
   ordinary body-check diagnostics. All bodies of an import SCC are checked
   before any of its modules is finalized (initialization checks, reference
   summaries, sealing, publication).

Phases 1-4 live in :func:`_prepare_program`, returning the prepared
per-module environments and tables in :class:`_PreparedProgram`;
:func:`check_program` runs phase 5 over that result.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Mapping, assert_never, cast
from weakref import WeakValueDictionary

from agnette.agl.artifact_cache import (
    RetainedSources,
    module_dependencies,
    module_fingerprints,
    retain_checked_modules,
    retain_library_preparation,
    retain_module_headers,
    retained_checked_modules,
    retained_library_preparation,
    retained_module_headers,
    retained_module_sources,
)
from agnette.agl.diagnostics import AglError, CycleAlias, Diagnostic, alias_cycle_error
from agnette.agl.modules.ids import ModuleId, rebind_diagnostic_spelling
from agnette.agl.scope.program import ResolvedProgram, Speller, TopLevelSpeller
from agnette.agl.scope.symbols import DeclarationKey, ModuleResolution, ScopePath
from agnette.agl.self_validation import self_validation_enabled
from agnette.agl.semantics.analyses import compute_uninhabited, uninhabitable_message
from agnette.agl.semantics.evidence import ImpliedEv
from agnette.agl.semantics.persistent import PersistentDict
from agnette.agl.semantics.type_table import (
    DeclId,
    DeclKey,
    NominalOwner,
    TypeTable,
    create_seeded_type_table,
    decl_def_sort_key,
    qualified_decl_name,
)
from agnette.agl.semantics.types import Type
from agnette.agl.syntax.nodes import (
    BuiltinVarDecl,
    EnumDef,
    ExceptionDef,
    FuncDef,
    LetDecl,
    Program,
    RecordDef,
    TypeAlias,
    VarDecl,
    VariantDef,
    exported_binding_name,
    scope_names,
    signature_items,
    static_binding_node_id,
    static_function_items,
    static_items,
    static_trait_items,
    static_type_items,
)
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.typecheck.builder import (
    _TypeBuilder,
    reconcile_inline_member_arities,
    reject_supertrait_cycle,
)
from agnette.agl.typecheck.checker import (
    _check_module_bodies,
    _Checker,
    _finalize_import_scc,
    _ModuleBodies,
    is_constant_builtin_call,
    prepare_module_headers,
    require_static_root_constant,
)
from agnette.agl.typecheck.constant_bindings import (
    ModuleConstantBindings,
    require_acyclic_initialization,
)
from agnette.agl.typecheck.declaration_validation import (
    SessionBuiltinDeclarations,
    validate_builtin_declaration_uniqueness,
    validate_method_declaration_collisions,
)
from agnette.agl.typecheck.env import (
    AglTypeError,
    BindingTypeFact,
    CheckedModule,
    CheckedModuleImage,
    DeclaredHeaderSeed,
    EnvironmentFacts,
    FunctionSignature,
    GenericAliasDef,
    GenericTypeDef,
    ProgramAliasResolution,
    PublishedModuleSurface,
    TopLevelSpelling,
    TypeEnvironment,
    UnappliedGenericTypeError,
    _assert_checked_module_annotations_closed,
    _assert_checked_types_closed,
    assert_checked_module_output_closed,
    dereference_slot_constructor_ref,
)
from agnette.agl.typecheck.function_inference import (
    CandidateModule,
    FunctionSignatureRecord,
    ModuleCandidateComponent,
    candidate_records_for,
    declared_records_for,
    infer_module_component_candidates,
    publish_candidate_signature,
    register_method_header,
    resolve_function_header,
)
from agnette.agl.typecheck.instances import validate_instances
from agnette.agl.typecheck.member_evidence import initialization_bindings
from agnette.agl.typecheck.trait_members import (
    declared_signature_record,
    register_trait_members,
    reject_member_name_clashes,
)
from agnette.util.graph import GraphCycleError, toposort

# ---------------------------------------------------------------------------
# Output types
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CheckedProgram:
    """Immutable output of :func:`check_program`.

    ``modules``
        Maps each :class:`~agnette.agl.modules.ids.ModuleId` to its
        :class:`CheckedModule`.
    ``entry_id``
        The entry module's identity, as the loaded graph keys it: its owning
        package's declared module id, or
        :data:`~agnette.agl.modules.ids.ENTRY_ID` for a source with no module
        identity.
    ``program_type_table``
        Whole-program type table mapping ``(ModuleId, scope_path, name)`` to the fully-built
        :class:`~agnette.agl.semantics.types.Type` object stamped with the owning
        ``module_id``.  Built in the program pre-pass; shared (read-only) across
        all per-module environments.
    ``warnings``
        All non-fatal type-check diagnostics collected across all modules, in
        module-traversal order.
    ``import_sccs``
        Loader-computed reverse-topological import components, retained for
        dependency-ordered lowering after this pass's presentation ordering.
    ``module_fingerprints``
        Each retainable module's dependency identity, keying its lowered IR.
    ``module_dependencies``
        Each retainable module's dependencies, itself included: the modules
        whose sources its fingerprint covers.
    ``builtins_follow_sources``
        Whether every built-in name denotes what the loaded library sources
        make it denote. Not so while a REPL session declares one itself: then
        library artifacts derived from this program must not be shared.
    ``implied_constraints``
        The hidden evidence entries of every declaration that takes any, by
        declaration id (``typecheck/implied.py``).
    """

    modules: dict[ModuleId, CheckedModule]
    entry_id: ModuleId
    program_type_table: dict[DeclKey, Type]
    warnings: tuple[Diagnostic, ...]
    import_sccs: tuple[tuple[ModuleId, ...], ...]
    resource_roots: Mapping[ModuleId, Path | None]
    module_fingerprints: Mapping[ModuleId, bytes] = field(default_factory=dict)
    module_dependencies: Mapping[ModuleId, tuple[ModuleId, ...]] = field(default_factory=dict)
    builtins_follow_sources: bool = True
    implied_constraints: Mapping[int, tuple[ImpliedEv, ...]] = field(default_factory=dict)


def program_funcdefs(
    modules: Mapping[ModuleId, CheckedModule],
) -> Iterator[tuple[ModuleId, CheckedModule, FuncDef]]:
    """Yield every ``program def`` declaration across *modules*, with its owning module.

    The one walk over a checked program's ``program def`` declarations, so
    every table keyed on a program -- the lowerer's symbol, function and
    signature tables, and the driver's discovered declaration infos -- is
    built from the same traversal in the same order.
    """
    return (
        (module_id, checked_module, item)
        for module_id, checked_module in modules.items()
        for item in static_items(checked_module.resolved.program.body.items)
        if isinstance(item, FuncDef) and item.is_program
    )


type TypeLabeller = Callable[[ModuleId, Type], str | None]
"""Labels a type as a module writes it; ``None`` leaves the type its runtime name."""


def top_level_type_labeller(program: ResolvedProgram, checked: CheckedProgram) -> TypeLabeller:
    """Return a labeller of *checked*'s types as each module's top level writes them.

    *checked* is *program*'s checked output, so it checks exactly *program*'s modules.
    """
    table = checked.modules[checked.entry_id].type_env.type_table
    spellings: dict[ModuleId, TopLevelSpelling] = {}

    def label(module_id: ModuleId, typ: Type) -> str:
        if module_id not in spellings:
            speller = program.top_level_type_speller(module_id)
            spellings[module_id] = TopLevelSpelling(speller, table)
        with spellings[module_id].within():
            return repr(typ)

    return label


def assert_checked_program_closed(
    checked: CheckedProgram,
    reused_modules: frozenset[ModuleId] = frozenset(),
    sealed_modules: frozenset[ModuleId] = frozenset(),
) -> None:
    """Assert that all program-level checked output is safe to lower.

    A module named in *reused_modules* arrived unchanged from an earlier
    compilation that already sealed it. Its artifact is the very object that
    was validated then and is immutable, so re-asserting it can only reach the
    same conclusion; the whole-program tables below are rebuilt every call and
    are always validated. A freshly sealed environment needs no second scan;
    its newly published module annotations are still validated here.
    """
    for module_id, module in checked.modules.items():
        if module_id in reused_modules:
            continue
        if module_id in sealed_modules:
            _assert_checked_module_annotations_closed(module)
        else:
            assert_checked_module_output_closed(module)
    _assert_checked_types_closed(checked.program_type_table.values(), owner="checked module graph")
    # The remaining whole-program tables (the shared TypeTable and the generic /
    # alias maps) are the same instances on every module env, so validate them
    # once here rather than on every per-module seal.
    checked.modules[checked.entry_id].type_env.assert_shared_tables_closed()


# ---------------------------------------------------------------------------
# Program type pre-pass helpers
# ---------------------------------------------------------------------------


def _decl_key(module_id: ModuleId, item: RecordDef | EnumDef | ExceptionDef | TypeAlias) -> DeclKey:
    """Return a declaration's structured nominal identity."""
    return (module_id, scope_names(item.scope_path), item.name)


@dataclass(frozen=True, slots=True)
class _ProgramTypeTables:
    """Mutable whole-program tables; published module interfaces are immutable."""

    types: dict[DeclKey, Type] = field(default_factory=dict)
    generics: dict[DeclKey, GenericTypeDef] = field(default_factory=dict)
    aliases: dict[DeclKey, GenericAliasDef] = field(default_factory=dict)

    def copy(self) -> _ProgramTypeTables:
        return _ProgramTypeTables(self.types.copy(), self.generics.copy(), self.aliases.copy())


@dataclass(frozen=True, slots=True)
class _ModuleTypeSeeds:
    """The program tables' type and generic entries, grouped by owning module.

    Every module environment is seeded with its own declarations under their
    bare names. Grouping the whole-program tables once makes each seeding
    proportional to that module's own declarations instead of the program's,
    the same way :func:`_declared_header_seed` does for declared headers.
    """

    types: Mapping[ModuleId, tuple[tuple[str, Type], ...]]
    generics: Mapping[ModuleId, tuple[tuple[str, GenericTypeDef], ...]]

    def seed(self, env: TypeEnvironment, mid: ModuleId) -> None:
        """Register *mid*'s own types and generic types by bare name."""
        for name, typ in self.types.get(mid, ()):
            env.register_type(name, typ)
        for name, gdef in self.generics.get(mid, ()):
            env.register_generic_type(name, gdef)


def _module_type_seeds(tables: _ProgramTypeTables) -> _ModuleTypeSeeds:
    """Group the program type and generic tables by owning module."""
    types: dict[ModuleId, list[tuple[str, Type]]] = {}
    generics: dict[ModuleId, list[tuple[str, GenericTypeDef]]] = {}
    for (mid, scope_path, name), typ in tables.types.items():
        types.setdefault(mid, []).append(("::".join((*scope_path, name)), typ))
    for (mid, scope_path, name), gdef in tables.generics.items():
        generics.setdefault(mid, []).append(("::".join((*scope_path, name)), gdef))
    return _ModuleTypeSeeds(
        types={mid: tuple(entries) for mid, entries in types.items()},
        generics={mid: tuple(entries) for mid, entries in generics.items()},
    )


def _prepass_nominal_types(env: TypeEnvironment) -> Iterator[NominalOwner]:
    """The source-owned type handles of a type pre-pass *env*.

    The pre-pass registers only nominal declarations as types; aliases stay
    alias targets there.
    """
    return (cast(NominalOwner, typ) for _name, typ in env.non_builtin_type_items())


def _sync_program_env_extensions(
    mid: ModuleId,
    env: TypeEnvironment,
    tables: _ProgramTypeTables,
) -> None:
    """Copy reconciled type metadata into the program tables."""
    for typ in _prepass_nominal_types(env):
        key = (mid, typ.scope_path, typ.name)
        tables.types[key] = typ
        tables.generics.pop(key, None)
    for _generic_name, gdef in env.all_generic_types().items():
        key = (mid, gdef.template.scope_path, gdef.template.name)
        tables.generics[key] = gdef
        tables.types.pop(key, None)


type _TypeDeclItem = RecordDef | EnumDef | ExceptionDef | TypeAlias


def _resolve_body_for_one(
    key: DeclKey,
    item: _TypeDeclItem,
    per_module_builders: dict[ModuleId, _TypeBuilder],
    tables: _ProgramTypeTables,
    cross_envs: Mapping[ModuleId, TypeEnvironment],
) -> None:
    """Resolve the body of one type declaration and update the program tables.

    Called once per key in a fixed deterministic order (no dependency
    ordering): every type reference is a handle, valid regardless of whether
    the referenced type's own body has been resolved yet.
    """
    mid, scope_path, name = key
    cross_env = cross_envs[mid]
    builder = per_module_builders[mid]
    display_name = "::".join((*scope_path, name))
    match item:
        case RecordDef():
            builder.build_record(display_name)
        case EnumDef():
            builder.build_enum(display_name)
        case ExceptionDef():
            builder.build_exception(display_name)
        case TypeAlias(type_params=()):
            target = cross_env.resolve_type_expr(item.type_expr, span=item.span)
            tables.types[key] = cross_env.alias_template(display_name, target, ())
        case TypeAlias(type_params=type_params):
            builder.validate_alias(replace(item, name=display_name))
            template = cross_env.resolve_type_expr(
                item.type_expr, span=item.span, type_vars=frozenset(type_params)
            )
            tables.aliases[key] = GenericAliasDef(
                type_params=type_params,
                template=cross_env.alias_template(display_name, template, type_params),
            )
        case _ as unreachable:  # pragma: no cover
            assert_never(unreachable)


def _collect_type_declarations(resolved: ResolvedProgram) -> dict[DeclKey, _TypeDeclItem]:
    """Index every user-declared type declaration across all modules by its key.

    Covers every ``RecordDef``, ``EnumDef``, ``ExceptionDef``, and
    ``TypeAlias``, including aliases whose resolved type is a primitive (e.g.
    ``type Number = int``). Builtin-shadowing types never reach here:
    ``_TypeBuilder.collect_shells_only`` (Step A) rejects them first.

    Its keys are the fixed order in which Step B resolves every declaration's
    body. They are MORE than ``program_type_table`` holds during shell
    collection, since aliases have no shell: the program table is populated
    with nominal shells and gains alias resolutions as each body is resolved.
    """
    return {
        _decl_key(mid, item): item
        for mid, rmod in resolved.modules.items()
        for item in static_type_items(rmod.resolved.program.body.items)
    }


def _declaration_spans(
    modules: Mapping[ModuleId, ModuleResolution],
) -> dict[DeclarationKey, SourceSpan]:
    """Index source spans for declarations available to program-wide diagnostics."""
    return {
        key: ref.decl_span
        for module in modules.values()
        for key, ref in module.declarations.items()
    }


def _find_type_decl_span(resolved: ResolvedProgram, key: DeclKey) -> SourceSpan:
    """Return the declaration span of the nominal type declaration *key*.

    *key* names a top-level or scoped declaration, or an inline enum member
    keyed under its enum's scope path. Used to attach a real source span to
    the whole-program inhabitation error (see :func:`_build_program_type_table`):
    the resolved module ASTs are already in hand, so the span is a plain lookup
    rather than anything carried through the type table itself (a ``TypeDef``
    has no span — it is a pure semantic description, the same shape
    ``_TypeBuilder`` produces for every module).
    """
    spans: dict[DeclKey, SourceSpan] = {}
    for decl_key, item in _collect_type_declarations(resolved).items():
        spans[decl_key] = item.span
        if isinstance(item, EnumDef):
            module_id, scope_path, name = decl_key
            for member in item.members:
                if isinstance(member, VariantDef):
                    spans[(module_id, (*scope_path, name), member.name)] = member.span
    return spans[key]


def _raise_first_uninhabited(
    uninhabited: frozenset[DeclId],
    type_table: TypeTable,
    resolved: ResolvedProgram,
) -> None:
    """Raise ``AglTypeError`` for the first uninhabited declaration, sorted deterministically."""
    typedef = min(
        (type_table.typedef_of(decl_id) for decl_id in uninhabited), key=decl_def_sort_key
    )
    key = (typedef.module_id, typedef.scope_path, typedef.name)
    span = _find_type_decl_span(resolved, key)
    raise AglTypeError(uninhabitable_message(typedef.kind, qualified_decl_name(typedef)), span=span)


def _build_program_type_table(
    resolved: ResolvedProgram,
    *,
    type_table: TypeTable,
    entry_seed_env: TypeEnvironment | None = None,
    cached_modules: Mapping[ModuleId, PublishedModuleSurface] | None = None,
    prepared_tables: _ProgramTypeTables | None = None,
) -> _ProgramTypeTables:
    """Phase 1: collect and resolve all public type declarations across all modules.

    Returns the whole-program declaration tables (see
    :class:`_ProgramTypeTables`), whose ``types`` maps
    ``(ModuleId, scope_path, name)`` → the
    ``RecordType``/``EnumType``/``ExceptionType`` handle or resolved-alias
    ``Type``. *prepared_tables* are those of modules *type_table* already
    holds, which the result extends.

    The pre-pass is genuinely whole-program two-phase:

    Step A: Register every declared name's handle for ALL modules.  Records,
            enums, and exceptions get their handle entered into the type
            table directly (a handle carries no field/variant data, so there
            is nothing left to fill in later — forward references within or
            across modules are valid immediately), and a standard-library
            ``builtin exception``'s handle is also published as its identity
            (:meth:`~agnette.agl.semantics.type_table.TypeTable.declare_standard_builtin_exception`).
            Inline member arity is provisional until its resolved fields
            reveal which owner parameters survive aliases.
            Type aliases are registered as lazy program alias keys (their target
            type is not known until the alias body is resolved, so they have
            no handle entry yet).

    Step B: Resolve every type body in a fixed deterministic order (sorted by
            ``(ModuleId.segments, scope_path, name)``) with no ordering
            constraint — every nominal field/variant/element type reference,
            and every exception base, is a handle, valid regardless of
            whether the referenced declaration's own body has been resolved
            yet. Aliases are resolved lazily when referenced so
            alias dependencies do not impose a body ordering, while recursive
            aliases are still rejected.

    Step C: Once every body is resolved, run the inhabitation fixpoint
            (:func:`~agnette.agl.semantics.analyses.compute_uninhabited`) over the
            whole shared table and reject the first uninhabited declaration
            (sorted by declaration name, see
            :func:`~agnette.agl.semantics.type_table.decl_def_sort_key`), at its
            declaration span.

    Cross-module type cycles are allowed (a cycle may span any modules, the
    same as same-module mutual recursion) as long as the declarations
    involved are inhabited — e.g. modA imports modB for a Color enum used in
    modA.Foo fields, and modB imports modA for modA.Foo used in modB.Bar
    fields via an ``array``/``dict`` field or an enum base-case variant.
    """
    interfaces = {
        mid: cm.interface
        for mid, cm in (cached_modules or {}).items()
        if cm.published_signatures is not None
    }
    for interface in interfaces.values():
        for definition in interface.definitions:
            type_table.register(definition)
        for trait in interface.traits:
            type_table.register_trait(trait)
        for binding in interface.trait_bindings:
            type_table.bind_builtin_trait(binding)
        for alias in interface.alias_defs:
            type_table.register_alias(alias)
        for instance in interface.instances:
            type_table.register_instance(instance)

    # Step A: register every declared name's handle for all modules.
    # For records/enums: register the handle in both the per-module env AND
    # the program tables.  For aliases: register in the per-module env only
    # (their entry is added to the type table in Step B, once resolved).
    per_module_envs: dict[ModuleId, TypeEnvironment] = {}

    for mid, rmod in resolved.modules.items():
        if mid in interfaces:
            continue
        # Header collection needs private state, not the authoritative shared
        # table. Fork only this fresh entry environment, before collecting shells.
        entry_seed = entry_seed_env if mid == resolved.entry_id else None
        env = TypeEnvironment(
            module_id=mid,
            type_table=None if entry_seed is None else entry_seed.type_table.fork(),
            owner_declarations=rmod.resolved.owner_declarations,
        )
        if entry_seed is not None:
            env.seed_from(
                entry_seed,
                merge_type_table=False,
                retired_member_scopes=resolved.retired_member_scopes,
            )
        # The builder is transient: it only collects headers into ``env``
        # (which bootstraps ``program_type_table`` below).  Body resolution
        # uses the cross-module builders built later, not this one.
        _TypeBuilder(
            env,
            module_id=mid,
            attributes=rmod.resolved.attributes,
        ).collect_shells_only(rmod.resolved.program)
        per_module_envs[mid] = env

    # Collect record/enum handles into the shared program type table.
    # Aliases are NOT added here — their entries will be written in Step B
    # after their target type is resolved.
    tables = _ProgramTypeTables() if prepared_tables is None else prepared_tables.copy()
    for mid, env in per_module_envs.items():
        for handle in _prepass_nominal_types(env):
            tables.types[(mid, handle.scope_path, handle.name)] = handle

    # Cross-module generic type definitions carry no field shape (a GenericTypeDef
    # is just a type-parameter count plus a TypeVarType-stamped template — the
    # same "shell" data a non-generic handle carries), so — like
    # the type table above — they are collected here in Step A rather than
    # gated on that module's own body-resolution order in Step B: a qualified
    # generic application (e.g. ``lib::Box[int]``) inside a field of a type
    # declared in a module that sorts before ``lib`` in the fixed body-resolution
    # order must still resolve. Inline enum-member entries are reconciled after
    # their resolved fields determine their true captured parameters. Aliases
    # need resolved targets rather than shells, so program environments resolve
    # them lazily.
    for mid, env in per_module_envs.items():
        for _name, gdef in env.all_generic_types().items():
            tables.generics[(mid, gdef.template.scope_path, gdef.template.name)] = gdef
    alias_decls: dict[DeclKey, TypeAlias] = {}
    for mid, rmod in resolved.modules.items():
        if mid in interfaces:
            continue
        program = rmod.resolved.program
        for item in static_type_items(program.body.items):
            if isinstance(item, TypeAlias):
                alias_decls[_decl_key(mid, item)] = item
    program_alias_keys = frozenset(alias_decls)

    for interface in interfaces.values():
        tables.types.update(interface.types)
        tables.generics.update(interface.generics)
        tables.aliases.update(interface.aliases)

    # Build per-module cross-module-aware environments and builders for
    # body resolution.  Each env knows the full program tables and its own
    # module's ImportEnv so qualified and import-tail-exposed type refs resolve.
    # Builders own these environments; alias callbacks must not retain them.
    cross_envs: WeakValueDictionary[ModuleId, TypeEnvironment] = WeakValueDictionary()
    cross_builders: dict[ModuleId, _TypeBuilder] = {}
    resolving_aliases: list[DeclKey] = []
    module_order = {mid: index for index, mid in enumerate(resolved.modules)}

    def _resolve_program_alias(key: DeclKey) -> Type | None:
        alias_mid = key[0]
        item = alias_decls[key]
        if key in resolving_aliases:
            raise alias_cycle_error(
                AglTypeError,
                (
                    CycleAlias(
                        (module_order[cyclic[0]], alias_decls[cyclic].span.start_offset),
                        "::".join((*cyclic[1], cyclic[2])),
                        alias_decls[cyclic].span,
                    )
                    for cyclic in resolving_aliases[resolving_aliases.index(key) :]
                ),
            )
        resolving_aliases.append(key)
        try:
            env = cross_envs[alias_mid]
            name = "::".join((*key[1], key[2]))
            # An alias forced from elsewhere resolves in its declaring module's
            # env, which holds scope's selections for the target's type names.
            type_params = item.type_params
            if type_params:
                template = env.resolve_type_expr(
                    item.type_expr,
                    span=item.span,
                    type_vars=frozenset(type_params),
                )
                tables.aliases[key] = GenericAliasDef(
                    type_params=type_params,
                    template=env.alias_template(name, template, type_params),
                )
                return None
            resolved = env.alias_template(
                name, env.resolve_type_expr(item.type_expr, span=item.span), ()
            )
            tables.types[key] = resolved
            return resolved
        finally:
            resolving_aliases.pop()

    program_aliases = ProgramAliasResolution(
        keys=program_alias_keys, resolver=_resolve_program_alias
    )
    for mid, rmod in resolved.modules.items():
        if mid in interfaces:
            continue
        cross_env = TypeEnvironment(
            program_type_table=tables.types,
            program_generic_table=tables.generics,
            program_alias_table=tables.aliases,
            program_aliases=program_aliases,
            module_id=mid,
            type_table=type_table,
            owner_declarations=rmod.resolved.owner_declarations,
        )
        if mid == resolved.entry_id and entry_seed_env is not None:
            cross_env.seed_from(
                entry_seed_env,
                merge_type_table=False,
                retired_member_scopes=resolved.retired_member_scopes,
            )
        # Seed with own type shells so bare-name local refs resolve.
        for name, t in per_module_envs[mid].non_builtin_type_items():
            cross_env.register_type(name, t)
        cross_envs[mid] = cross_env
        # Build a _TypeBuilder that uses the cross-module env and has the
        # headers and alias targets registered (for build_record/build_enum/
        # build_exception to work).
        builder = _TypeBuilder(
            cross_env,
            module_id=mid,
            attributes=rmod.resolved.attributes,
        )
        builder.collect_shells_only(rmod.resolved.program)
        cross_builders[mid] = builder

    # Aliases can erase enum-owner parameters from inline member
    # records. Finalize every member shell before resolving any declaration
    # body, so a forward reference observes the same arity as a backward one.
    reconcile_inline_member_arities(
        cross_builders, lambda mid: _sync_program_env_extensions(mid, cross_envs[mid], tables)
    )

    # Use the COMPLETE set of declared type keys (including aliases), NOT just
    # the record/enum handles already in the type table, as the fixed
    # resolution order for Step B below.
    type_decls = {
        key: item
        for key, item in _collect_type_declarations(resolved).items()
        if key[0] not in interfaces
    }

    # Step B: resolve every type body in a fixed deterministic order, with no
    # dependency-ordering constraint of any kind: every reference is a handle,
    # valid whether or not the referenced declaration's own body has been
    # resolved yet. That holds for an exception's ``extends`` base too,
    # including the canonical ``Exception`` an omitted ``extends`` takes,
    # whose identity Step A published (``TypeTable.exception_root``).
    def source_decl_sort_key(key: DeclKey) -> tuple[tuple[str, ...], tuple[str, ...], str]:
        return (key[0].segments, key[1], key[2])

    resolved_bodies: set[DeclKey] = set()
    for key in sorted(type_decls, key=source_decl_sort_key):
        try:
            _resolve_body_for_one(key, type_decls[key], cross_builders, tables, cross_envs)
        except UnappliedGenericTypeError as exc:
            # The rejection carries the generic's definition for display, so its
            # own body is resolved first, wherever it sorts.
            template = exc.generic_def.template
            declaration = (template.module_id, template.scope_path, template.name)
            if declaration in type_decls and declaration not in resolved_bodies:
                with suppress(AglError):
                    _resolve_body_for_one(
                        declaration, type_decls[declaration], cross_builders, tables, cross_envs
                    )
            raise
        resolved_bodies.add(key)
    # Traits resolve their supertraits once every module's trait shells are
    # registered, in any order, and may not form a cycle.
    trait_items = {
        (mid, scope_names(item.scope_path), item.name): item
        for mid, rmod in resolved.modules.items()
        if mid not in interfaces
        for item in static_trait_items(rmod.resolved.program.body.items)
    }
    for key in sorted(trait_items, key=source_decl_sort_key):
        cross_builders[key[0]].build_trait(trait_items[key])
    reject_supertrait_cycle(type_table, {item.node_id: item.span for item in trait_items.values()})
    # A body registers no further type handle, so the program tables take each
    # module's reconciled handles once, after every body.
    for mid, env in cross_envs.items():
        _sync_program_env_extensions(mid, env, tables)

    # Builtin contracts may inspect referenced enum-member record fields, so
    # validate only after every type body has been resolved.  This preserves
    # the order-free handle phase while making contract validation structural.
    # The derived half runs only once every module's self-standing shapes have
    # passed, so an invalid builtin is reported at the declaration that
    # carries it whichever module declares it -- and in every module set the
    # artifact cache leaves to check.
    for derived in (False, True):
        for builder in cross_builders.values():
            builder.validate_builtin_contracts(derived=derived)

    # Step C: every body is now resolved, so the inhabitation fixpoint can
    # run over the whole shared table (this program's declarations plus the
    # builtin/prelude defs, all trivially inhabited). This is the only
    # inhabitation check the pipeline runs; Phase 4's per-module re-check
    # never repeats it.
    uninhabited = compute_uninhabited(type_table)
    if uninhabited:
        _raise_first_uninhabited(uninhabited, type_table, resolved)

    return tables


# ---------------------------------------------------------------------------
# Phase 2: whole-program function-signature pre-pass
# ---------------------------------------------------------------------------


def _build_program_func_sig_table(
    resolved: ResolvedProgram,
    tables: _ProgramTypeTables,
    module_seeds: _ModuleTypeSeeds,
    type_table: TypeTable,
    entry_seed_env: TypeEnvironment | None = None,
    cached_modules: Mapping[ModuleId, PublishedModuleSurface] | None = None,
) -> dict[int, FunctionSignatureRecord]:
    """Phase 2: collect explicit top-level function signatures across modules.

    The table initially contains only functions with declared return types.
    Import-SCC candidate discovery later adds concrete candidate records; it
    never exposes a provisional signature across a module boundary.

    The pre-pass uses temporary per-module environments seeded with the
    program-wide type tables and each module's ``ImportEnv``. It resolves only
    header type expressions; no body is checked. The resulting node-id-keyed
    signatures can safely seed every module environment, making explicitly
    annotated cross-module recursion independent of module traversal order.
    """
    result: dict[int, FunctionSignatureRecord] = {}

    for mid, rmod in resolved.modules.items():
        cached = cached_modules.get(mid) if cached_modules is not None else None
        if cached is not None and cached.published_signatures is not None:
            result.update(cached.published_signatures)
            continue
        program = rmod.resolved.program

        # Build a cross-module-aware env for this module, seeded with its own
        # types so bare-name local type refs in param annotations resolve.
        env = TypeEnvironment(
            program_type_table=tables.types,
            program_generic_table=tables.generics,
            program_alias_table=tables.aliases,
            module_id=mid,
            type_table=type_table,
            owner_declarations=rmod.resolved.owner_declarations,
        )
        # The shared table already holds the session's declarations beneath
        # this entry's own (see ``TypeEnvironment.seed_from``).
        if mid == resolved.entry_id and entry_seed_env is not None:
            env.seed_from(
                entry_seed_env,
                merge_type_table=False,
                retired_member_scopes=resolved.retired_member_scopes,
            )
        # Seed the module's own types, and its own generic types so bare-name
        # local generic refs in param/return annotations (e.g. `o: Option[T]`)
        # resolve here too.
        module_seeds.seed(env, mid)

        for item in static_function_items(program.body.items):
            if item.is_synthetic:
                continue
            receiver_owner = rmod.resolved.receiver_owner_for(mid, item)
            if item.return_type is None:
                continue

            signature, _function_type, _receiver = resolve_function_header(
                env,
                item,
                result_type=item.return_type,
                attributes=rmod.resolved.attributes,
                receiver_owner=receiver_owner,
            )
            result[item.node_id] = declared_signature_record(
                mid, item, signature, scope_names(item.scope_path)
            )

        for trait in static_trait_items(program.body.items):
            register_trait_members(env, mid, rmod.resolved.attributes, trait, result)

    _reject_module_member_name_clashes(
        {
            mid: rmod.resolved
            for mid, rmod in resolved.modules.items()
            if cached_modules is None or mid not in cached_modules
        },
        type_table,
    )
    return result


def _reject_module_member_name_clashes(
    modules: Mapping[ModuleId, ModuleResolution], type_table: TypeTable
) -> None:
    """Reject trait member clashes across the supplied modules."""
    reject_member_name_clashes(
        (
            (mid, trait)
            for mid, module in modules.items()
            for trait in static_trait_items(module.program.body.items)
        ),
        type_table,
    )


def _scope_constant_bindings(
    module_resolved: ModuleResolution, module_id: ModuleId
) -> ModuleConstantBindings:
    """Classify one module's constants from scope-resolved data alone.

    No checker-time slot resolution exists yet when the static-binding
    pre-pass runs, so constancy is decided here exactly as the checker later
    decides it, from scope's own constructor classification.
    """
    return ModuleConstantBindings(
        module_resolved,
        module_id,
        is_constructor=lambda node_id: (
            dereference_slot_constructor_ref(
                node_id,
                resolution=module_resolved.resolution,
                constructor_refs=module_resolved.constructor_refs,
                slot_constructor_refs={},
            )
            is not None
        ),
        is_constant_builtin=lambda node_id: is_constant_builtin_call(module_resolved, node_id),
    )


def _constant_dependency_order(
    bindings: Mapping[int, LetDecl | VarDecl], constants: ModuleConstantBindings
) -> list[int]:
    """Order one module's static bindings so a named constant is typed before its reader.

    A constant may name another constant of its own module in either source
    direction, so an unannotated binding's inferred type can depend on a later
    one. A cyclic set keeps source order: the constant-expression check reports
    the cycle itself once the first of them is screened.
    """
    position = {node_id: index for index, node_id in enumerate(bindings)}
    deps = {
        node_id: constants.dependencies(item.value) & bindings.keys()
        for node_id, item in bindings.items()
    }
    try:
        return toposort(bindings, deps, key=position.__getitem__)
    except GraphCycleError:
        return list(bindings)


def _build_program_static_binding_table(
    resolved: ResolvedProgram,
    module_envs: Mapping[ModuleId, TypeEnvironment],
    cached_modules: Mapping[ModuleId, PublishedModuleSurface] | None = None,
) -> dict[int, Type]:
    """Resolve every exported static ``let``/``var`` binding for cross-module access.

    Module-root and scoped bindings initialize before importers execute.
    Annotated: resolve the annotation directly. Unannotated: the static-root
    constant-expression rule already required of every module-level initializer
    in an importable module (``checker.require_static_root_constant``) means an
    unannotated binding's type depends only on its own initializer and on the
    constants that initializer names -- never on candidate function inference,
    which has not run yet -- so it is screened for constancy and then typed
    with a throwaway ``_Checker``'s ``infer_static_initializer_type`` over this
    module's own prepared environment (the same pattern
    ``function_inference._seed_candidate_visible_bindings`` uses), which
    installs no binding and writes nothing beyond the initializer's own
    ordinary node types. A named constant is typed first and its type installed
    into the environment, so a binding that names one resolves it there.

    A non-static-root module (the REPL, or a ``-c`` entry with no ``program
    def`` of its own) is skipped: it is never imported, so nothing reads its
    published types. A loose file with its own ``program def`` is still
    static-root despite carrying ``ENTRY_ID`` (no package identity), since
    its own defs need root bindings' types seeded just like an importable
    module's -- hence the ``static_root`` test here, not an ``ENTRY_ID`` one.

    A module served from the artifact cache is never re-checked here: its
    published binding types are read directly off its ``published_binding_types``.
    """
    result: dict[int, Type] = {}
    for mid, loaded in resolved.modules.items():
        module_resolved = loaded.resolved
        if not module_resolved.static_root:
            continue
        cached = cached_modules.get(mid) if cached_modules is not None else None
        if cached is not None and cached.published_binding_types is not None:
            result.update(cached.published_binding_types)
            continue
        env = module_envs[mid]
        constants = _scope_constant_bindings(module_resolved, mid)
        bindings = {
            static_binding_node_id(item): item
            for item in static_items(module_resolved.program.body.items)
            if isinstance(item, (LetDecl, VarDecl)) and exported_binding_name(item) is not None
        }
        with env.module_spelling():
            checker: _Checker | None = None
            for decl_node_id in _constant_dependency_order(bindings, constants):
                item = bindings[decl_node_id]
                if item.type_ann is not None:
                    binding_type = env.resolve_type_expr(
                        item.type_ann, span=item.span, type_vars=frozenset()
                    )
                else:
                    require_static_root_constant(item.value, module_resolved, constants=constants)
                    if checker is None:
                        checker = _Checker(
                            env=env,
                            resolved=module_resolved,
                            module_id=mid,
                        )
                    binding_type = checker.infer_static_initializer_type(item)
                result[decl_node_id] = binding_type
                env.set_binding_type(decl_node_id, binding_type)
    return result


def _build_program_builtin_var_table(
    resolved: ResolvedProgram,
    module_envs: Mapping[ModuleId, TypeEnvironment],
) -> dict[int, Type]:
    """Compute binding types for every ``builtin var`` across all modules.

    Every binding uses its declared type, resolved in its owning module's complete type
    environment: an engine setting's keeps the aliases it is written with, and
    the body check verifies it is the setting's registry type.
    """
    result: dict[int, Type] = {}
    for mid, loaded in resolved.modules.items():
        env = module_envs[mid]
        with env.module_spelling():
            for item in static_items(loaded.resolved.program.body.items):
                if isinstance(item, BuiltinVarDecl):
                    result[item.node_id] = env.resolve_type_expr(
                        item.type_ann, span=item.span, type_vars=frozenset()
                    )
    return result


# ---------------------------------------------------------------------------
# Per-module checking helper
# ---------------------------------------------------------------------------


def _module_function_signatures(
    program: Program, env: TypeEnvironment
) -> dict[str, FunctionSignature]:
    """Return checked schemes declared by *program*, keyed by their local names.

    A program environment carries imported schemes during checking, keyed by
    declaration node id.  They support resolved occurrences but are not
    declarations of the module being published.
    """
    signatures: dict[str, FunctionSignature] = {}
    for item in program.body.items:
        if not isinstance(item, FuncDef) or item.scope_path or item.is_synthetic:
            continue
        signatures[item.name] = env.function_signature_of(item.node_id)
    return signatures


def _module_static_binding_types(program: Program, env: TypeEnvironment) -> dict[int, Type]:
    """Return this module's own published static-binding types, keyed by node id.

    Read straight off the authoritative post-check environment -- the same
    source ``_module_function_signatures`` reads signatures from -- not off the
    static-binding pre-pass table, so a published type always matches what the
    ordinary body check installed.
    """
    result: dict[int, Type] = {}
    for item in static_items(program.body.items):
        if not isinstance(item, (LetDecl, VarDecl)) or exported_binding_name(item) is None:
            continue
        node_id = static_binding_node_id(item)
        result[node_id] = env.binding_type_of(node_id)
    return result


def _declared_header_seed(
    declared_func_sig_table: Mapping[int, FunctionSignatureRecord],
    prepared: DeclaredHeaderSeed | None = None,
) -> DeclaredHeaderSeed:
    """Collect the declared headers every module environment is seeded with.

    Mirrors the per-module registration in :func:`_prepare_module_environment`,
    including ``register_function_signature``'s root-scope-only rule for the
    name-keyed table. The result extends *prepared*, which it leaves intact.
    """
    binding_types: PersistentDict[int, Type] = (
        PersistentDict() if prepared is None else prepared.binding_types.fork()
    )
    signatures = {} if prepared is None else dict(prepared.signatures)
    signatures_by_node_id = {} if prepared is None else dict(prepared.signatures_by_node_id)
    for node_id, record in declared_func_sig_table.items():
        binding_types[node_id] = record.function_type
        signatures_by_node_id[node_id] = record.signature
        if not record.scope_path:
            signatures[record.name] = record.signature
    return DeclaredHeaderSeed(
        binding_types=binding_types,
        signatures=signatures,
        signatures_by_node_id=signatures_by_node_id,
    )


def _prepare_module_environment(
    mid: ModuleId,
    resolved: ModuleResolution,
    tables: _ProgramTypeTables,
    module_seeds: _ModuleTypeSeeds,
    declared_func_sig_table: dict[int, FunctionSignatureRecord],
    type_table: TypeTable,
    type_speller: Speller,
    top_level_type_speller: TopLevelSpeller,
    entry_seed_env: TypeEnvironment | None = None,
    declared_seed: DeclaredHeaderSeed | None = None,
    retired_member_scopes: frozenset[ScopePath] = frozenset(),
    instance_modules: frozenset[ModuleId] | None = None,
) -> TypeEnvironment:
    """Build one module's environment before program-wide candidate discovery.

    The env is seeded with:
    - The module's own types (from ``module_seeds``).
    - The program tables + import env for cross-module lookups.
    - Explicitly declared function signatures from the whole-program pre-pass
      (``declared_func_sig_table``: ``program_func_sig_table`` filtered to
      ``FunctionReturnSource.DECLARED``), seeded before any body is checked.
      Their globally unique ``node_id`` keys make declared cross-module calls
      independent of per-module checking order. Candidate (unannotated-function)
      records are deliberately excluded here: the import-SCC coordinator
      publishes each one, by the narrower rule ``publish_candidate_signature``
      enforces, only after its dependency SCC closes -- for both a freshly
      inferred candidate and one restored from a cached module's
      ``published_signatures``.
    - ``type_table``: the single ``TypeTable`` instance shared by every module
      in this program (the same one built and dual-written in the type pre-pass),
      so this module's own re-check dual-writes into the same table.
    - ``entry_seed_env``: the session type env, seeded first so that prior REPL
      bindings are available. The caller supplies it for the entry module only,
      with ``retired_member_scopes`` excluding whatever this entry's own
      redeclarations retire, so a retiring entry's type positions agree with
      scope's value/pattern/``is`` positions from the start.
    - ``declared_seed``: the declared headers above, already collected for the
      whole program, so the constructor copies them instead of this function
      registering them one by one. Absent for a module whose tables cannot
      start from the shared copy -- the REPL entry, seeded from its session env.
    """
    env = TypeEnvironment(
        program_type_table=tables.types,
        program_generic_table=tables.generics,
        program_alias_table=tables.aliases,
        module_id=mid,
        type_table=type_table,
        declared_seed=declared_seed,
        owner_declarations=resolved.owner_declarations,
        type_speller=type_speller,
        top_level_type_speller=top_level_type_speller,
        instance_modules=instance_modules,
    )

    # Seed from the REPL session type env first (for the entry module in REPL
    # program context).  Program tables override on collision, so the entry's own types
    # and function signatures always shadow any session binding with the same name.
    # ``type_table`` here is the SAME shared instance the type pre-pass
    # (``_build_program_type_table``) already seeded from this same
    # ``entry_seed_env`` and then advanced with this entry's own declarations,
    # so re-merging its name index now would regress it onto a name this
    # entry just redeclared (see ``TypeEnvironment.seed_from``).
    if entry_seed_env is not None:
        env.seed_from(
            entry_seed_env, merge_type_table=False, retired_member_scopes=retired_member_scopes
        )

    # Seed env with the module's own fully-resolved types so they're
    # accessible by bare name (no qualifier needed within the module).
    module_seeds.seed(env, mid)

    # Seed explicit binding types from the whole-program header collection.
    # Only DECLARED records reach this loop (see ``declared_func_sig_table``
    # above); a candidate is published later, once its dependency SCC closes,
    # by the narrower rule ``publish_candidate_signature`` shares with the
    # import-SCC loop's fully-cached branch below.
    #
    # Three tables are seeded, each keyed globally uniquely by node_id except
    # the name-keyed one:
    # - _binding_types: used by _check_varref to look up the callee type when
    #   the callee VarRef resolves to a cross-module FuncDef's decl_node_id.
    # - _function_signatures_by_node_id: used by _check_declared_name_call to
    #   look up the correct signature for any callee by its globally-unique
    #   decl_node_id, so same-name collisions across modules never matter here.
    # - _function_signatures (name-keyed, root scope only): every module's
    #   declared signatures land here under a shared bare name; nothing looks
    #   this table up by name, so a same-name collision across modules is
    #   inert -- Phase 4's own re-check still calls ``register_function_signature`` for
    #   this module's own declarations, but only to keep the table live for
    #   ``all_function_signatures()``, not because a later lookup depends on it.
    # ``declared_seed`` carries the same four tables this loop would build, so
    # the caller passes it wherever the constructor can copy them wholesale
    # instead.  The loop remains for the REPL entry module, whose tables start
    # from the session env above and so cannot share the program-wide seed.
    if declared_seed is None:
        for node_id, record in declared_func_sig_table.items():
            env.set_binding_type(node_id, record.function_type)
            env.register_function_signature_by_node_id(node_id, record.signature)
            env.register_function_signature(
                record.name, record.signature, scope_path=record.scope_path
            )

    return env


def _prepare_headers(
    modules: Mapping[ModuleId, ModuleResolution],
    module_envs: Mapping[ModuleId, TypeEnvironment],
    ordered_mids: tuple[ModuleId, ...],
    retainable: RetainedSources | None,
) -> None:
    """Phase 3's header pass: build every module's types and function headers.

    Preparing one module's headers resolves every declaration body and every
    declared function header the module owns, then writes the results into its
    own environment and its methods into the program's shared type table. All
    of it is a function of the module and its import/export closure --
    exactly what *retainable* keys on -- so a retainable
    module journals its writes and a later compilation replays that journal
    instead of resolving the same declarations again. The entry module, which
    has no stable identity across programs, is never retainable and is always
    prepared from source.

    The shared table's *declarations* are deliberately not journaled: Phase 1
    resolved and registered every one of them before this pass runs, and what
    this pass registers is that same content again. The parity test over a
    replayed preparation compares the whole table, so a Phase 1 that stopped
    registering a declaration would fail there rather than silently leave a
    memo-served compilation short of one.
    """
    retained = retained_module_headers(retainable) if retainable is not None else {}
    prepared: dict[ModuleId, EnvironmentFacts] = {}
    for mid in ordered_mids:
        env = module_envs[mid]
        facts = retained.get(mid)
        if facts is not None:
            # Retained headers belong only to imports. Their declared function
            # bindings are already seeded graph-wide; replay would build maps
            # discarded by the common binding snapshot.
            facts = EnvironmentFacts(
                tuple(fact for fact in facts.entries if not isinstance(fact, BindingTypeFact))
            )
            env.replay(facts)
            continue
        journaled = retainable is not None and mid in retainable
        if journaled:
            env.begin_facts()
        with env.module_spelling():
            prepare_module_headers(modules[mid], env=env, module_id=mid)
        if journaled:
            prepared[mid] = env.end_facts()
    if retainable is not None and prepared:
        retain_module_headers(retainable, prepared)


def _infer_component(
    modules: Mapping[ModuleId, ModuleResolution],
    module_envs: Mapping[ModuleId, TypeEnvironment],
    mids: tuple[ModuleId, ...],
    publication_envs: tuple[TypeEnvironment, ...],
    declaration_spans: Mapping[DeclarationKey, SourceSpan],
) -> dict[int, FunctionSignatureRecord]:
    """Infer and publish one import component's candidate signatures."""
    candidates = tuple(
        CandidateModule(modules[mid], module_envs[mid], mid, declaration_spans) for mid in mids
    )
    return {
        record.declaration_node_id: record
        for record in infer_module_component_candidates(
            ModuleCandidateComponent(candidates, publication_envs)
        )
    }


def _seed_program_bindings(
    module_envs: Mapping[ModuleId, TypeEnvironment],
    entry_id: ModuleId,
    declared_seed: DeclaredHeaderSeed,
    binding_types: Mapping[int, Type],
) -> None:
    """Install common bindings once, then fork their immutable map per import.

    Imported headers write only declared function bindings, already in the
    declared seed; their static bindings are in this completed program table.
    The entry additionally owns synthetic headers and possibly session facts,
    so overlay its existing map instead of replacing it. Candidate publication
    and authoritative fact journals start later and remain module-local.
    """
    bindings = declared_seed.binding_types.fork()
    for node_id, typ in binding_types.items():
        bindings[node_id] = typ
    # Forks inherit validated values without marking them as local writes.
    # Check the common contribution once rather than on every module's seal.
    if self_validation_enabled():
        _assert_checked_types_closed(binding_types.values(), owner="program binding seed")
    for mid, env in module_envs.items():
        if mid == entry_id:
            for node_id, typ in binding_types.items():
                env.set_binding_type(node_id, typ)
        else:
            env.restore_binding_types(bindings.fork())


@dataclass(frozen=True, slots=True)
class _PreparedProgram:
    """Per-module environments and whole-program tables ready for Phase 4.

    Returned by :func:`_prepare_program`, which runs Phases 1-3: the
    whole-program type and function-signature pre-passes, per-module
    environment preparation, and import-SCC candidate inference. Phase 4
    re-checks each module's own body against its prepared environment; a
    module named in ``cached_checked_modules`` at that point is reused
    unchecked instead. ``type_table``, ``tables``, ``declared_seed`` and
    ``binding_types`` are the shared state a preparation of further modules
    copies and extends.
    """

    module_envs: dict[ModuleId, TypeEnvironment]
    type_table: TypeTable
    tables: _ProgramTypeTables
    program_func_sig_table: dict[int, FunctionSignatureRecord]
    declared_seed: DeclaredHeaderSeed
    binding_types: dict[int, Type]
    candidate_records: dict[int, FunctionSignatureRecord]
    declaration_spans: dict[DeclarationKey, SourceSpan]

    @property
    def program_type_table(self) -> dict[DeclKey, Type]:
        return self.tables.types


def _shared_libraries(
    resolved: ResolvedProgram,
    entry_seed_env: TypeEnvironment | None,
    cached_checked_modules: Mapping[ModuleId, CheckedModule | CheckedModuleImage],
    retainable: RetainedSources | None,
) -> tuple[CheckedModule, ...] | None:
    """The imports whose preparation is a function of themselves alone, or ``None``.

    That holds when every import is reused as the very checked module it was,
    and none of them could read the entry: not imported by an import, and
    declaring no builtin types, which every module's artifacts may read. A
    REPL entry's session types are seeded beneath the imports, so it never
    shares their preparation.
    """
    if entry_seed_env is not None or retainable is None:
        return None
    entry = resolved.graph.modules[resolved.entry_id]
    libraries: list[CheckedModule] = []
    for mid, module in resolved.modules.items():
        if mid == resolved.entry_id:
            continue
        checked = cached_checked_modules.get(mid)
        sources = retainable.get(mid)
        if (
            not isinstance(checked, CheckedModule)
            or checked.resolved is not module.resolved
            or checked.published_signatures is None
            or sources is None
            or any(source is entry for source in sources)
        ):
            return None
        libraries.append(checked)
    return tuple(libraries)


def _prepare_program(
    resolved: ResolvedProgram,
    entry_seed_env: TypeEnvironment | None = None,
    cached_checked_modules: Mapping[ModuleId, CheckedModule | CheckedModuleImage] | None = None,
    retainable: RetainedSources | None = None,
    session_builtin_declarations: SessionBuiltinDeclarations | None = None,
) -> _PreparedProgram:
    """Run Phases 1-3 of :func:`check_program`: prepare, but do not check, every module.

    *cached_checked_modules* supplies checked non-entry modules whose bodies
    are immutable and can be reused; each is still prepared here like every
    other module (a cached module adds an extra method-header registration
    pass on top), because the environments this returns serve fresh modules
    and cached ones alike. Only the *cache-free* call (no
    *cached_checked_modules*, no *retainable*) reproduces exactly what a
    fresh, cache-free compilation would build for every environment -- the
    seam a test uses to obtain one for
    :meth:`~agnette.agl.typecheck.env.CheckedModuleImage.rehydrate`.

    *retainable* names, per module, everything its artifacts could have been
    derived from, and enables the header memo: Phase 3's header preparation
    is journaled per module and replayed on a later compilation instead of
    re-resolving every declaration body and function header. Omitted, every
    module's headers are prepared from source.

    When every import is reused unchanged and cannot read the entry
    (:func:`_shared_libraries`), the imports' preparation is shared by every
    program importing exactly them, and extended by each with its entry alone;
    only the entry then gets an environment, the only one Phase 4 reads.

    *session_builtin_declarations* carries a REPL session's builtin
    identities from earlier, still-live entries -- see
    :func:`~agnette.agl.typecheck.declaration_validation.validate_builtin_declaration_uniqueness`.
    """
    cached_checked_modules = cached_checked_modules or {}
    libraries = _shared_libraries(resolved, entry_seed_env, cached_checked_modules, retainable)
    if libraries is None:
        return _prepare_modules(
            resolved,
            resolved,
            entry_seed_env=entry_seed_env,
            cached_checked_modules=cached_checked_modules,
            retainable=retainable,
            session_builtin_declarations=session_builtin_declarations,
        )
    shared = retained_library_preparation(libraries)
    if shared is None:
        imports = replace(
            resolved,
            modules={mid: m for mid, m in resolved.modules.items() if mid != resolved.entry_id},
        )
        prepared = _prepare_modules(
            resolved,
            imports,
            cached_checked_modules=cached_checked_modules,
            retainable=retainable,
        )
        # Their environments serve only reused bodies, which no later phase reads.
        shared = replace(prepared, module_envs={})
        retain_library_preparation(libraries, shared)
    entry = replace(resolved, modules={resolved.entry_id: resolved.modules[resolved.entry_id]})
    return _prepare_modules(
        resolved,
        entry,
        prepared=shared,
        session_builtin_declarations=session_builtin_declarations,
    )


def _prepare_modules(
    resolved: ResolvedProgram,
    program: ResolvedProgram,
    *,
    prepared: _PreparedProgram | None = None,
    entry_seed_env: TypeEnvironment | None = None,
    cached_checked_modules: Mapping[ModuleId, CheckedModule | CheckedModuleImage] | None = None,
    retainable: RetainedSources | None = None,
    session_builtin_declarations: SessionBuiltinDeclarations | None = None,
) -> _PreparedProgram:
    """Prepare *program*'s modules, a dependency-closed part of *resolved*, on *prepared*'s.

    *prepared* holds every other module of *resolved*, none of which imports
    one of *program*'s; it is copied, never changed. See :func:`_prepare_program`.
    """
    cached_checked_modules = cached_checked_modules or {}

    # One TypeTable shared by every module in this program: the type pre-pass
    # dual-writes into it below, and Phase 4 re-checks each module's own
    # declarations against the SAME instance, so the whole program's declarations
    # land in one table regardless of per-module checking order.
    if prepared is not None:
        shared_type_table = prepared.type_table.fork()
    elif entry_seed_env is not None:
        shared_type_table = entry_seed_env.type_table.fork()
    else:
        shared_type_table = create_seeded_type_table()
    rebind_diagnostic_spelling(shared_type_table.spelling_labels)

    # Phase 1: build the program-wide type table with all module types stamped
    # with their owning module_id.  Also collects cross-module generic type defs
    # and parameterized aliases from the per-module envs built during body
    # resolution.
    tables = _build_program_type_table(
        program,
        type_table=shared_type_table,
        entry_seed_env=entry_seed_env,
        cached_modules=cached_checked_modules,
        prepared_tables=None if prepared is None else prepared.tables,
    )
    # Grouped once here, for both the signature pre-pass and every module
    # environment below.
    module_seeds = _module_type_seeds(tables)

    # Phase 2: build the program-wide explicit function-signature table.
    # It resolves declared header type expressions without checking bodies;
    # unannotated functions are inferred inference SCC by inference SCC in Phase 3.
    own_func_sig_table = _build_program_func_sig_table(
        program,
        tables,
        module_seeds,
        shared_type_table,
        entry_seed_env=entry_seed_env,
        cached_modules=cached_checked_modules,
    )
    program_func_sig_table = (
        own_func_sig_table
        if prepared is None
        else prepared.program_func_sig_table | own_func_sig_table
    )

    # Phase 3: build every module environment before candidate inference. The
    # completed explicit headers are present in every environment, while each
    # dependency SCC later adds only its closed candidates. ``program_func_sig_table``
    # may already carry restored candidate records here (merged in from a cached
    # module's ``published_signatures`` by Phase 2), so bulk seeding is filtered
    # down to the declared subset -- a candidate publishes only through the
    # import-SCC loop below, whichever path (fresh or cached) produced it.
    declared_func_sig_table = declared_records_for(program_func_sig_table)
    inference_sccs = tuple(scc for scc in resolved.graph.sccs if scc[0] in program.modules)
    ordered_mids = tuple(mid for inference_scc in inference_sccs for mid in inference_scc)
    module_envs: dict[ModuleId, TypeEnvironment] = {}
    declared_seed = _declared_header_seed(
        declared_records_for(own_func_sig_table),
        None if prepared is None else prepared.declared_seed,
    )
    for mid in ordered_mids:
        module_envs[mid] = _prepare_module_environment(
            mid,
            program.modules[mid].resolved,
            tables,
            module_seeds,
            declared_func_sig_table,
            shared_type_table,
            program.type_speller(mid),
            program.top_level_type_speller(mid),
            entry_seed_env=entry_seed_env if mid == program.entry_id else None,
            declared_seed=(
                None if entry_seed_env is not None and mid == program.entry_id else declared_seed
            ),
            retired_member_scopes=program.retired_member_scopes,
            instance_modules=(
                None
                if mid == program.entry_id
                else frozenset(m.module_id for m in resolved.graph.dependency_closures()[mid])
            ),
        )

    modules = {mid: module.resolved for mid, module in program.modules.items()}
    declaration_spans = _declaration_spans(modules)
    if prepared is not None:
        declaration_spans = prepared.declaration_spans | declaration_spans

    _prepare_headers(modules, module_envs, ordered_mids, retainable)

    # Static let/var bindings and builtin vars need each module's headers
    # finalized (record/enum/exception bodies, constructor arities) so that a
    # binding's own initializer diagnostic never preempts a type-declaration
    # diagnostic from the same module. They need each module's complete type
    # environment, while the environments themselves need those types only for
    # later body checks, so seed the completed binding tables into every
    # module for cross-module references only after computing them here.
    binding_types = _build_program_static_binding_table(
        program, module_envs, cached_modules=cached_checked_modules
    ) | _build_program_builtin_var_table(program, module_envs)
    if prepared is not None:
        binding_types = prepared.binding_types | binding_types
    _seed_program_bindings(module_envs, program.entry_id, declared_seed, binding_types)

    for mid, retained in cached_checked_modules.items():
        env = module_envs[mid]
        # `retained` may be a `CheckedModuleImage`, which carries no `resolved`
        # (see the module docstring's rehydration seam). This program's own
        # `resolved.modules[mid].resolved` is the identical object for a full
        # `CheckedModule` too, by the identity gate `check_program` applies
        # before including it here -- so reading it uniformly needs no
        # instance check.
        rmod = program.modules[mid].resolved
        for item in static_function_items(rmod.program.body.items):
            owner = rmod.receiver_owner_for(mid, item)
            record = (retained.published_signatures or {}).get(item.node_id)
            if item.return_type is not None or owner is None or record is None:
                continue
            signature, _, receiver = resolve_function_header(
                env,
                item,
                result_type=record.signature.result,
                attributes=rmod.attributes,
                receiver_owner=owner,
            )
            register_method_header(env, item, signature, receiver, mid)

    own_modules = {mid: module.resolved for mid, module in program.modules.items()}
    all_modules = {mid: module.resolved for mid, module in resolved.modules.items()}
    validate_builtin_declaration_uniqueness(
        own_modules if prepared is None else all_modules,
        program.entry_id,
        session_builtin_declarations,
    )
    try:
        # The prepared modules passed alone, so a collision involves one of
        # these modules' declarations, which this check reaches through the
        # table's members of every other owner.
        validate_method_declaration_collisions(own_modules, shared_type_table)
    except AglTypeError:
        if prepared is None:
            raise
        # Retained owners carry no spans: report what a whole-program check does.
        validate_method_declaration_collisions(all_modules, shared_type_table)
    validate_instances(
        {mid: program.modules[mid].resolved for mid in ordered_mids},
        module_envs,
        shared_type_table,
        declaration_spans,
    )

    # The prepared modules' candidates are closed: publish them like a
    # dependency SCC's below, by node id only, as none is declared here.
    prepared_candidates = {} if prepared is None else prepared.candidate_records
    for record in prepared_candidates.values():
        for env in module_envs.values():
            publish_candidate_signature(
                env,
                declaring_env=None,
                declaration_node_id=record.declaration_node_id,
                name=record.name,
                scope_path=record.scope_path,
                signature=record.signature,
                function_type=record.function_type,
            )

    # Candidate discovery follows the reverse-topological dependency SCC
    # sequence. A cycle is one cross-module function graph; a dependency
    # SCC's concrete records are available before its importers are considered.
    # Each SCC's closed signatures are published only into itself and the later
    # SCCs (their potential importers); earlier SCCs are dependencies that
    # cannot reference it, so registering there would be wasted work.
    for index, inference_scc in enumerate(inference_sccs):
        publication_envs = tuple(
            module_envs[mid] for later_scc in inference_sccs[index:] for mid in later_scc
        )
        if all(
            mid in cached_checked_modules
            and cached_checked_modules[mid].published_signatures is not None
            for mid in inference_scc
        ):
            # Every module in this SCC was served from cache, so none of its
            # candidates are (re)inferred here -- but a restored candidate still
            # publishes through the same rule a freshly inferred one would
            # (``publish_candidate_signature``), into this SCC's own declaring
            # env by name and into this same ``publication_envs`` by node id.
            for mid in inference_scc:
                declaring_env = module_envs[mid]
                published = cached_checked_modules[mid].published_signatures or {}
                for record in candidate_records_for(published).values():
                    for env in publication_envs:
                        publish_candidate_signature(
                            env,
                            declaring_env=declaring_env,
                            declaration_node_id=record.declaration_node_id,
                            name=record.name,
                            scope_path=record.scope_path,
                            signature=record.signature,
                            function_type=record.function_type,
                        )
            continue
        program_func_sig_table.update(
            _infer_component(
                modules, module_envs, inference_scc, publication_envs, declaration_spans
            )
        )

    # The full program table mixes declared and candidate records; filter to
    # the candidate subset once and share it across every module's Phase 4 check.
    candidate_records = candidate_records_for(program_func_sig_table)

    return _PreparedProgram(
        module_envs=module_envs,
        type_table=shared_type_table,
        tables=tables,
        program_func_sig_table=program_func_sig_table,
        declared_seed=declared_seed,
        binding_types=binding_types,
        candidate_records=candidate_records,
        declaration_spans=declaration_spans,
    )


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def check_program(
    resolved: ResolvedProgram,
    entry_seed_env: TypeEnvironment | None = None,
    cached_checked_modules: Mapping[ModuleId, CheckedModule | CheckedModuleImage] | None = None,
    session_builtin_declarations: SessionBuiltinDeclarations | None = None,
) -> CheckedProgram:
    """Run the full type-checking pass over a :class:`ResolvedProgram`.

    Parameters
    ----------
    resolved:
        Output of :func:`~agnette.agl.scope.program.resolve_program`.
    entry_seed_env:
        When given, the entry module's ``TypeEnvironment`` is seeded from this
        environment before the program type table and function signatures are
        installed.  Used by the REPL program context to make prior session
        bindings available in program entries.
    cached_checked_modules:
        Checked non-entry modules from an unchanged REPL bootstrap snapshot. Their
        bodies are immutable and can be reused after this call has rebuilt the
        whole-program declaration and signature context for the fresh entry.
        Whatever this leaves uncovered is looked up in the process-global
        artifact cache, which may answer with a full ``CheckedModule`` (reused
        as-is) or a ``CheckedModuleImage`` (rehydrated onto this call's own
        prepared environment) -- and this pass's own results are retained
        there for the next compilation -- except under an ``entry_seed_env``,
        whose session types this call seeds the shared type table from, so its
        results are not a function of the loaded modules alone.
    session_builtin_declarations:
        A REPL session's builtin type and def identities from earlier,
        still-live entries, keyed by scoped name to the declaring module and
        its enclosing scope path -- see
        :func:`~agnette.agl.typecheck.declaration_validation.validate_builtin_declaration_uniqueness`.
        ``None`` outside the REPL.

    Returns
    -------
    CheckedProgram
        Per-module type side tables plus the shared program type table.

    Raises
    ------
    AglTypeError
        On the first static type violation in any module (first-error abort).
    """
    # An earlier compilation in this process already checked the modules behind
    # this program; a caller-supplied image (a REPL session's) wins over it.
    retainable = retained_module_sources(resolved.graph)
    # Session-owned builtin types are absent from this graph's source keys.
    source_builtins = entry_seed_env is None or all(
        declaration.module_id != resolved.entry_id and declaration.module_id in resolved.modules
        for declaration in entry_seed_env.type_table.builtin_declarations().values()
    )
    reusable: dict[ModuleId, CheckedModule | CheckedModuleImage] = (
        dict(retained_checked_modules(retainable)) if source_builtins else {}
    )
    if cached_checked_modules is not None:
        # A REPL full object supersedes an artifact-cache image by design: if
        # it later fails the identity gate below, the module is re-checked in
        # full even though a valid image was available -- correct, since a
        # superseded REPL module should be re-checked, not restored stale.
        reusable.update(cached_checked_modules)
    # A full object must be the exact current `ResolvedModule` -- an in-process
    # identity check. An image carries no `resolved` to compare against: it
    # reaches `reusable` only through `_served`'s own source-identity (memory)
    # or content digest (disk) for the module's dependencies, including
    # program-wide builtin types. Node ids are content-derived, so membership
    # in `resolved.modules` is the only condition an image still needs here.
    cached_checked_modules = {
        mid: cm
        for mid, cm in reusable.items()
        if mid in resolved.modules
        and (not isinstance(cm, CheckedModule) or cm.resolved is resolved.modules[mid].resolved)
    }

    prepared = _prepare_program(
        resolved,
        entry_seed_env=entry_seed_env,
        cached_checked_modules=cached_checked_modules,
        # Replay imported headers onto this compilation's table. The entry
        # can affect their builtin context but is never itself retained.
        retainable=retainable,
        session_builtin_declarations=session_builtin_declarations,
    )
    module_envs = prepared.module_envs
    program_type_table = prepared.program_type_table
    program_func_sig_table = prepared.program_func_sig_table
    candidate_records = prepared.candidate_records
    declaration_spans = prepared.declaration_spans

    # Phase 4: ordinary body checking is the sole source of checked artifacts.
    # All bodies of an import SCC are checked before any of its modules is
    # finalized; cached modules are final already.
    checked_modules: dict[ModuleId, CheckedModule] = {}
    reused_modules: set[ModuleId] = set()
    sealed_modules: set[ModuleId] = set()

    # The hidden entries of every final declaration: a session's and reused modules', then
    # those each import SCC infers.
    implied: dict[int, tuple[ImpliedEv, ...]] = (
        {} if entry_seed_env is None else dict(entry_seed_env.implied_constraints)
    )
    for retained in cached_checked_modules.values():
        implied.update(retained.implied_constraints)

    def check_bodies(mid: ModuleId) -> _ModuleBodies:
        env = module_envs[mid]
        # The journal starts immediately before the module's own body check, once
        # every environment above is fully prepared: it must record exactly the
        # mutations that check makes on an otherwise-complete environment, not
        # the whole-program preparation (see
        # agnette.agl.typecheck.env.EnvironmentFacts / CheckedModuleImage).
        env.begin_facts()
        return _check_module_bodies(
            resolved.modules[mid].resolved,
            env=env,
            module_id=mid,
            candidate_records=candidate_records,
            declaration_spans=declaration_spans,
        )

    for component in resolved.graph.sccs:
        fresh: list[ModuleId] = []
        for mid in component:
            cached = cached_checked_modules.get(mid)
            if (
                isinstance(cached, CheckedModule)
                and cached.resolved is resolved.modules[mid].resolved
            ):
                checked_modules[mid] = cached
                reused_modules.add(mid)
            elif isinstance(cached, CheckedModuleImage):
                # Rehydrated, not reused: left out of `reused_modules` so
                # self-validation below covers it like a freshly checked module.
                # `retain_checked_modules` then holds the full object for later
                # compilations to reuse.
                checked_modules[mid] = cached.rehydrate(resolved.modules[mid], module_envs[mid])
            else:
                fresh.append(mid)
        for cp in _finalize_import_scc((check_bodies(mid) for mid in fresh), implied):
            mid = cp.module_id
            rmod = resolved.modules[mid]
            sealed_modules.add(mid)
            checked_modules[mid] = replace(
                cp,
                source_text=rmod.source_text,
                function_signatures=_module_function_signatures(rmod.resolved.program, cp.type_env),
                published_signatures={
                    item.node_id: program_func_sig_table[item.node_id]
                    for item in signature_items(rmod.resolved.program.body.items)
                    if item.node_id in program_func_sig_table
                },
                published_binding_types=_module_static_binding_types(
                    rmod.resolved.program, cp.type_env
                ),
            )

    for component in resolved.graph.sccs:
        if len(component) > 1:
            require_acyclic_initialization(
                initialization_bindings(checked_modules[mid]) for mid in component
            )

    # Preserve the established checked-module presentation order independently
    # from dependency-ordered inference and validation above. Warnings follow the
    # same presentation order so multi-module diagnostics stay stable.
    presentation_order = tuple(mid for mid in resolved.modules if mid != resolved.entry_id) + (
        resolved.entry_id,
    )

    checked = CheckedProgram(
        modules={mid: checked_modules[mid] for mid in presentation_order},
        entry_id=resolved.entry_id,
        program_type_table=program_type_table,
        warnings=tuple(
            warning for mid in presentation_order for warning in checked_modules[mid].warnings
        ),
        import_sccs=resolved.import_sccs,
        resource_roots={mid: resolved.graph.resource_root_for(mid) for mid in presentation_order},
        implied_constraints=implied,
        module_fingerprints=module_fingerprints(retainable) if entry_seed_env is None else {},
        module_dependencies=module_dependencies(retainable) if entry_seed_env is None else {},
        builtins_follow_sources=entry_seed_env is None
        or all(
            declaration.module_id != resolved.entry_id and declaration.module_id in resolved.modules
            for declaration in checked_modules[resolved.entry_id]
            .type_env.type_table.builtin_declarations()
            .values()
        ),
    )
    if self_validation_enabled():
        assert_checked_program_closed(checked, frozenset(reused_modules), frozenset(sealed_modules))
    if entry_seed_env is None:
        retain_checked_modules(retainable, checked_modules)
    return checked
