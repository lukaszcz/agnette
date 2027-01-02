"""Whole-program module lowering for the AgL typeless execution IR.

``lower_program`` links a match-compiled program into a single
:class:`~agnette.agl.ir.program.ExecutableProgram` with one shared
symbol/function/nominal table and per-module initializer sequences.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Iterator, Mapping
from itertools import chain

from agnette.agl.artifact_cache import (
    ir_validated_with,
    retain_ir_validated_with,
)
from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.ir.builtin_vars import BuiltinVarKey, builtin_var_key
from agnette.agl.ir.contracts import ExceptionFieldEncode, ParamDecoder
from agnette.agl.ir.ids import FunctionId, NominalId, SourceId, SymbolId
from agnette.agl.ir.nodes import IrExpr
from agnette.agl.ir.program import (
    DescriptorTables,
    ExceptionShows,
    ExecutableModule,
    ExecutableProgram,
    FunctionDescriptor,
    HostEvidence,
    IrProgramParam,
    IrTest,
    NominalDescriptor,
    NominalKind,
    ResolvedResource,
    SourceFile,
    SymbolDescriptor,
)
from agnette.agl.ir.show_plans import ShowPlan
from agnette.agl.ir.static_keys import (
    FunctionParamKey,
    HostParamKey,
    StaticBindingKey,
    static_binding_key,
)
from agnette.agl.ir.validate import validate_ir
from agnette.agl.lower import module as module_cache
from agnette.agl.lower.descriptors import DescriptorRegistry
from agnette.agl.lower.lowerer import (
    _add_builtin_nominals,
    _LinkState,
    _Lowerer,
    builtin_nominals_from_declarations,
    lower_closed_show,
    reserved_fallback_superseded,
    reserved_field_defaults,
)
from agnette.agl.lower.nominal_descriptors import nominal_descriptor, trait_descriptor
from agnette.agl.matchcompile import MatchCompiledProgram
from agnette.agl.modules.ids import STD_ENV_ID, ModuleId
from agnette.agl.self_validation import self_validation_enabled
from agnette.agl.semantics.evidence import (
    EvidenceBuilder,
    EvidenceTerm,
    ImpliedEv,
    InstanceEv,
    host_show_term,
    instance_decls,
)
from agnette.agl.semantics.shapes import ShapeBuilder
from agnette.agl.semantics.show_plans import UnboundedShow, analyze_show, marker_plan, show_plan
from agnette.agl.semantics.traits import NO_GIVENS
from agnette.agl.semantics.type_table import TypeDef, TypeTable
from agnette.agl.semantics.types import Type, runtime_label
from agnette.agl.syntax.nodes import (
    BuiltinVarDecl,
    FuncDef,
    scope_names,
    static_binding_name,
    static_items,
)
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.type_schema import ExceptionFieldEncodes, build_param_decoder
from agnette.agl.typecheck.env import CheckedModule, FunctionSignature
from agnette.agl.typecheck.program import CheckedProgram, TypeLabeller, program_funcdefs
from agnette.util.text import normalize_newlines

__all__ = ["exception_shows", "lower_program"]


def _superseded_reserved(typedef: TypeDef, type_table: TypeTable) -> bool:
    """Return whether *typedef* is a reserved fallback a standard declaration owns.

    A reserved enum's member records go with their enum: a loaded declaration
    brings its own members, so the fallback's are unreachable too.
    """
    if not typedef.module_id.is_reserved:
        return False
    owner_name = typedef.scope_path[0] if typedef.scope_path else typedef.name
    return reserved_fallback_superseded(owner_name, type_table)


def _descriptor_for_skipped_identity(
    nominal: NominalId,
    type_table: TypeTable,
    field_defaults: Mapping[NominalId, tuple[IrExpr | None, ...]],
    built: Mapping[NominalId, NominalDescriptor],
) -> NominalDescriptor:
    """Build a descriptor for an identity a kept declaration references but that was itself skipped.

    A retained enum's member, or a retained exception's base, may itself be a
    reserved fallback superseded by a loaded standard declaration -- excluded
    from the main declaration pass, but still needed for IR identity and
    validation, so it is added here with ``bears_name_path=False``.
    """
    typedef = type_table.typedef_of(nominal.value)
    return nominal_descriptor(
        typedef,
        typedef.handle(),
        type_table,
        bears_name_path=False,
        field_defaults=field_defaults,
        built=built,
    )


def _add_missing_enum_member_descriptors(
    nominals: dict[NominalId, NominalDescriptor],
    type_table: TypeTable,
    field_defaults: Mapping[NominalId, tuple[IrExpr | None, ...]],
) -> None:
    """Close the nominal table over records referenced by retained enums.

    Usually an enum and all its members are emitted by the same declaration
    pass. A retained enum may instead reference a reserved member whose owning
    fallback enum was superseded, so that record still needs a non-name-bearing
    descriptor for IR identity and validation.
    """
    missing = {
        variant.member
        for descriptor in nominals.values()
        if descriptor.kind is NominalKind.ENUM
        for variant in descriptor.variants
        if variant.member not in nominals
    }
    for nominal in missing:
        nominals[nominal] = _descriptor_for_skipped_identity(
            nominal, type_table, field_defaults, nominals
        )


def _add_missing_exception_base_descriptors(
    nominals: dict[NominalId, NominalDescriptor],
    type_table: TypeTable,
    field_defaults: Mapping[NominalId, tuple[IrExpr | None, ...]],
) -> None:
    """Close the nominal table over exception bases referenced by retained exceptions.

    A kept exception may extend a reserved base whose owning fallback was
    itself superseded by a loaded standard declaration, so that base still
    needs a non-name-bearing descriptor, transitively up its own base chain.
    """
    pending = [
        descriptor.base
        for descriptor in nominals.values()
        if descriptor.kind is NominalKind.EXCEPTION
    ]
    while pending:
        nominal = pending.pop()
        if nominal is None or nominal in nominals:
            continue
        descriptor = _descriptor_for_skipped_identity(nominal, type_table, field_defaults, nominals)
        nominals[nominal] = descriptor
        pending.append(descriptor.base)


def _add_exception_field_encodes(
    encodes: dict[NominalId, tuple[ExceptionFieldEncode, ...]],
    nominals: Mapping[NominalId, NominalDescriptor],
    builder: ShapeBuilder,
) -> None:
    """Compile every registered exception's field encodes not yet in *encodes*.

    An exception's fields are fixed by its declaration identity, so a REPL
    link state keeps earlier entries' encodes. Inherited fields share their
    base's compiled entries.
    """
    type_table = builder.type_table
    compiler = ExceptionFieldEncodes(builder)
    for nominal, descriptor in nominals.items():
        if descriptor.kind is not NominalKind.EXCEPTION or nominal in encodes:
            continue
        typedef = type_table.typedef_of(nominal.value)
        encodes[nominal] = compiler.of(typedef.exception_handle())


def exception_shows(
    nominals: Mapping[NominalId, NominalDescriptor],
    type_table: TypeTable,
    implied: Mapping[int, tuple[ImpliedEv, ...]],
    symbol_of: Callable[[int], SymbolId],
    function_of: Callable[[int], FunctionId],
    descriptors: DescriptorRegistry,
) -> ExceptionShows | None:
    """How the exceptions of *nominals* that *type_table* declares use custom instances.

    A field whose type has no finite plan renders as a marker naming it. Instances declared
    by a later REPL entry change this, so every link builds it anew.
    """
    if not type_table.has_instances(BuiltinTrait.SHOW):
        return None
    builder = EvidenceBuilder(type_table, implied)

    def lowered(term: EvidenceTerm) -> IrExpr:
        return lower_closed_show(term, type_table, symbol_of, function_of, descriptors)

    planned: dict[NominalId, dict[str, tuple[ShowPlan, tuple[IrExpr, ...]]]] = {}
    own: dict[NominalId, IrExpr] = {}
    labels: dict[NominalId, dict[str, str]] = {}
    uses: set[int] = set()
    for nominal, descriptor in nominals.items():
        if descriptor.kind is not NominalKind.EXCEPTION or not type_table.has_typedef(
            nominal.value
        ):
            continue
        handle = type_table.typedef_of(nominal.value).exception_handle()
        goal = type_table.builtin_trait(BuiltinTrait.SHOW, (handle,))
        if any(type_table.instances_matching(goal.decl_id, handle)):
            term = host_show_term(handle, type_table, implied)
            if isinstance(term, InstanceEv):
                own[nominal] = lowered(term)
                uses.update(instance_decls((term,)))
        declared = type_table.exception_fields(handle)
        labels[nominal] = {name: runtime_label(typ) for name, typ in declared.items()}
        fields: dict[str, tuple[ShowPlan, tuple[IrExpr, ...]]] = {}
        for name, typ in declared.items():
            if not analyze_show(typ, type_table).custom:
                continue
            try:
                plan, requests = show_plan(typ, type_table, builder.show_context(NO_GIVENS))
                terms = tuple(builder.build(request, NO_GIVENS) for request in requests)
                extras = tuple(map(lowered, terms))
                uses.update(plan.instances, instance_decls(terms))
            except UnboundedShow:
                plan, extras = marker_plan(typ), ()
            fields[name] = (plan, extras)
        if fields:
            planned[nominal] = fields
    if not planned and not own:
        return None
    return ExceptionShows(
        trait=NominalId(type_table.builtin_trait(BuiltinTrait.SHOW).decl_id),
        fields=planned,
        own=own,
        labels=labels,
        instances={
            decl: symbol_of(decl)
            for fields in planned.values()
            for plan, _ in fields.values()
            for decl in plan.instances
        },
        uses=frozenset(uses),
    )


def _defaulted_members_constructed(cm: CheckedModule, type_table: TypeTable) -> set[int]:
    """Return default-body node ids for traits constructed explicitly or by block instances."""
    owner_ids = {
        ref.owner_decl_node_id
        for ref in chain(
            cm.resolved.constructor_refs.values(),
            cm.slot_constructor_refs.values(),
            cm.selected_constructor_refs.values(),
        )
    }
    owner_ids.update(
        instance.head.decl_id for instance in cm.interface.instances if instance.is_block
    )
    owners = (type_table.trait_declared_at(owner_id) for owner_id in owner_ids)
    return {
        member.decl_node_id
        for owner in owners
        if owner is not None
        for member in owner.members
        if member.has_default_body
    }


def _runtime_labels(_module_id: ModuleId, _typ: Type) -> None:
    """Leave every host parameter type its runtime name."""
    return None


def _program_signature(
    sig: FunctionSignature, builder: ShapeBuilder, module_id: ModuleId, label_type: TypeLabeller
) -> tuple[IrProgramParam, ...]:
    """Build one program's host-facing parameter signature from its checked type."""
    return tuple(
        IrProgramParam(
            name=param.name,
            kind=param.kind,
            required=not param.has_default,
            external_decoder=build_param_decoder(
                param.type, builder, label=label_type(module_id, param.type)
            ),
        )
        for param in sig.params
    )


def _program_signatures(
    modules: Mapping[ModuleId, CheckedModule],
    fn_node_to_sym: Mapping[int, SymbolId],
    builder: ShapeBuilder,
    label_type: TypeLabeller,
) -> dict[SymbolId, tuple[IrProgramParam, ...]]:
    """Build every linked ``program def``'s host-facing parameter signature."""
    result: dict[SymbolId, tuple[IrProgramParam, ...]] = {}
    for mid, cm, item in program_funcdefs(modules):
        sig = cm.type_env.function_signature_of(item.node_id)
        result[fn_node_to_sym[item.node_id]] = _program_signature(sig, builder, mid, label_type)
    return result


def _param_tables(
    modules: Mapping[ModuleId, CheckedModule],
    decl_to_sym: Mapping[int, SymbolId],
    fn_node_to_id: Mapping[int, FunctionId],
    builder: ShapeBuilder,
    label_type: TypeLabeller,
) -> tuple[
    dict[StaticBindingKey, SymbolId],
    dict[FunctionParamKey, tuple[FunctionId, int]],
    dict[HostParamKey, ParamDecoder],
    dict[HostParamKey, SourceSpan],
]:
    """Build host seed identities, decoders, and spans for every ``@param`` site.

    A binding maps to its symbol, a ``def`` parameter to its function and index.
    """
    bindings: dict[StaticBindingKey, SymbolId] = {}
    function_bindings: dict[FunctionParamKey, tuple[FunctionId, int]] = {}
    decoders: dict[HostParamKey, ParamDecoder] = {}
    spans: dict[HostParamKey, SourceSpan] = {}
    for module_id, checked_module in modules.items():
        for binding in checked_module.resolved.param_bindings():
            name = static_binding_name(binding.item)
            key = static_binding_key(module_id, binding.scope_path, name)
            bindings[key] = decl_to_sym[binding.node_id]
            binding_type = checked_module.type_env.binding_type_of(binding.node_id)
            decoders[key] = build_param_decoder(
                binding_type, builder, label=label_type(module_id, binding_type)
            )
            spans[key] = binding.item.span
        for function_binding in checked_module.resolved.function_param_bindings():
            param_key = FunctionParamKey(
                module_id,
                function_binding.scope_path,
                function_binding.function.name,
                function_binding.param.name,
            )
            decl_node_id = function_binding.function.node_id
            function_bindings[param_key] = (fn_node_to_id[decl_node_id], function_binding.index)
            signature = checked_module.type_env.function_signature_of(decl_node_id)
            param_type = signature.params[function_binding.index].type
            decoders[param_key] = build_param_decoder(
                param_type, builder, label=label_type(module_id, param_type)
            )
            spans[param_key] = function_binding.param.span
    return bindings, function_bindings, decoders, spans


def _host_parameters(
    module_id: ModuleId, cm: CheckedModule
) -> Iterator[tuple[HostParamKey, int, SourceSpan]]:
    """Yield the key, node id and span of every host parameter *cm* declares.

    A ``program def``'s ``@param`` parameter is yielded twice.
    """
    key: HostParamKey
    for _mid, _cm, item in program_funcdefs({module_id: cm}):
        path = scope_names(item.scope_path)
        for param in item.params:
            yield (
                FunctionParamKey(module_id, path, item.name, param.name),
                param.node_id,
                param.span,
            )
    for function_binding in cm.resolved.function_param_bindings():
        function, param = function_binding.function, function_binding.param
        key = FunctionParamKey(module_id, function_binding.scope_path, function.name, param.name)
        yield key, param.node_id, param.span
    for binding in cm.resolved.param_bindings():
        name = static_binding_name(binding.item)
        key = static_binding_key(module_id, binding.scope_path, name)
        yield key, binding.node_id, binding.item.span


def completion_instances(checked: CheckedProgram, key: HostParamKey) -> Iterator[ModuleId]:
    """Yield the modules declaring the instances that complete the host parameter *key*."""
    owners = {
        instance.decl_node_id: mid
        for mid, cm in checked.modules.items()
        for instance in cm.interface.instances
    }
    for mid, cm in checked.modules.items():
        for param_key, node_id, _span in _host_parameters(mid, cm):
            terms = cm.host_evidence.get(node_id)
            if param_key == key and terms is not None and terms.complete is not None:
                for decl in instance_decls((terms.complete.evidence,)):
                    yield owners[decl]


def _lower_host_evidence(
    lowerer: _Lowerer, module_id: ModuleId, cm: CheckedModule
) -> dict[HostParamKey, HostEvidence]:
    """Lower what the host reads *cm*'s parameters with."""
    return {
        key: lowerer.lower_host_evidence(terms, span)
        for key, node_id, span in _host_parameters(module_id, cm)
        if (terms := cm.host_evidence.get(node_id)) is not None
    }


def _lower_tests(
    lowerer: _Lowerer, cm: CheckedModule, fn_node_to_id: Mapping[int, FunctionId]
) -> dict[int, IrTest]:
    """Lower each test function of *cm*, with its cases, by declaration node id."""
    lowered: dict[int, IrTest] = {}
    for item in cm.resolved.test_functions():
        cases = cm.resolved.attributes.tests[item.node_id]
        if cases is None:
            lowered[item.node_id] = IrTest(fn_node_to_id[item.node_id], None)
            continue
        param_type = cm.type_env.function_signature_of(item.node_id).params[0].type
        lowered[item.node_id] = IrTest(
            fn_node_to_id[item.node_id],
            lowerer.lower_constant_array(cases, param_type),
            *lowerer.case_show(param_type),
        )
    return lowered


def _live_functions_and_symbols(
    link: _LinkState,
    live_modules: Iterable[ModuleId],
) -> tuple[dict[FunctionId, FunctionDescriptor], dict[SymbolId, SymbolDescriptor]]:
    """Drop function/symbol descriptors left behind by modules this program excludes.

    A REPL entry that fails partway through initializing newly imported
    library modules deliberately keeps the link image's allocation delta for
    the incomplete modules (see ``LinkImage.mark_linked``), so a later reload
    of one of them reuses the same declaration IDs. Those modules are then
    never retained by any later program: they stay out of every future
    entry's ``program.modules`` because nothing re-imports a module that
    failed to load. Their allocated ``FunctionDescriptor``/``SymbolDescriptor``
    entries would otherwise linger in ``link.functions``/``link.symbols``
    forever, orphaned from any module in the emitted program -- exactly what
    ``ir.validate`` treats as invalid. Filtering the emitted tables down to
    what the program's own modules own is a no-op for a non-REPL whole-program
    lowering, where ``live_modules`` already covers every module in ``link``.
    """
    live = frozenset(live_modules)
    functions = {
        fn_id: fn_desc for fn_id, fn_desc in link.functions.items() if fn_desc.module_id in live
    }
    symbols = {
        sym_id: sym_desc
        for sym_id, sym_desc in link.symbols.items()
        if (
            sym_desc.owner in live
            if isinstance(sym_desc.owner, ModuleId)
            else sym_desc.owner in functions
        )
    }
    return functions, symbols


def lower_program(
    compiled: MatchCompiledProgram,
    *,
    _link: _LinkState | None = None,
    _already_linked: frozenset[ModuleId] = frozenset(),
    _entry_source_text: str | None = None,
    label_type: TypeLabeller | None = None,
) -> ExecutableProgram:
    """Lower a whole-program match-compiled artifact to an
    :class:`~agnette.agl.ir.program.ExecutableProgram`.

    :param compiled: the statically match-compiled program to lower.
    :param label_type: names a host parameter's type, as its declaring module
        would, to the host; runtime names where it gives none or is omitted.
    :returns: the linked ``ExecutableProgram`` ready for evaluation.
    """
    # ``compiled`` validated itself when it was constructed; lowering adds
    # the IR self-check over its own output below.
    checked = compiled.checked
    link = _link if _link is not None else _LinkState()
    label = label_type if label_type is not None else _runtime_labels

    # Every per-module TypeEnvironment shares one TypeTable instance (built
    # during checking); pick the entry module's env to reach it.
    type_table = checked.modules[checked.entry_id].type_env.type_table
    # The one builder of this lowering: shapes are built once per declaration across modules.
    shape_builder = ShapeBuilder(type_table)

    # Rebuilt from scratch rather than folded into the link's prior table: the
    # shared ``TypeTable`` is itself what accumulates across REPL entries (a
    # new entry's type environment is seeded from the session's, merging in
    # every prior entry's declarations and its orphan set -- see
    # ``TypeEnvironment.seed_from``/``TypeTable.merge_from``), so rebuilding
    # from it on every lowering already keeps an earlier entry's ``builtin``
    # declaration live for a later entry that does not redeclare it, while
    # automatically dropping one an entry never promoted.
    link.builtin_nominals = builtin_nominals_from_declarations(type_table)

    module_source_ids: dict[ModuleId, SourceId] = {}
    import_peers = {
        mid: frozenset(component) - {mid} for component in checked.import_sccs for mid in component
    }
    for mid, cm in checked.modules.items():
        if mid in _already_linked:
            continue
        # Entry sources must not collide with module node ids or the host sentinel (-1).
        source_id = SourceId(
            cm.resolved.program.node_id
            if _link is None or mid != checked.entry_id
            else -2 - link.next_source
        )
        link.next_source += 1
        # The module's own frontend span already carries the exact label
        # static diagnostics use for it (canonical file path, "<repl>",
        # "<command>", ...; see ``modules.loader.entry_source_id``) -- reuse
        # it rather than the module identity's internal display spelling, so
        # a runtime raise's source (``RunError.source``) matches.
        display_name = cm.resolved.program.span.source.label
        module_source_text = (
            _entry_source_text
            if mid == checked.entry_id and _entry_source_text is not None
            else cm.source_text
        )
        normalized = normalize_newlines(module_source_text)
        link.sources[source_id] = SourceFile(
            display_name=display_name,
            normalized_text=normalized,
            is_standard_library=mid.is_standard_library,
        )
        module_source_ids[mid] = source_id

    # An INLINE member record (one declared bare inside its enum body, whose
    # scope path is the enum's own) is a semantic implementation detail of
    # that enum: it receives a descriptor only so runtime identity remains
    # complete, but must not be exposed as a companion namespace leaf of its
    # own (where e.g. ``Step::Continue`` would overwrite ``Step.Continue``).
    # A REFERENCED member (a qualified name naming a record declared
    # elsewhere, e.g. ``M::Go``) keeps its own independent name path -- it
    # may be a companion namespace leaf in its own right, and other enums may
    # reference the same record, so listing it as one enum's member must not
    # suppress it.
    inline_member_ids = {
        typedef.decl_node_id for typedef in type_table.entries() if typedef.is_inline_enum_member
    }

    # Phase 1 — pre-allocate every static runtime symbol before any
    # body is lowered. Function ids enable calls across root and named-scope
    # declaration paths; binding symbols make library lets/vars available to
    # their functions while their initializers retain dependency order below.
    module_lowerers: dict[ModuleId, _Lowerer] = {}
    # A retry continues its own allocation frontier and relowers, rather than
    # publishing an artifact containing descriptors from earlier attempts.
    fresh_libraries = {
        mid
        for mid, cm in checked.modules.items()
        if mid != checked.entry_id and cm.resolved.program.node_id not in link.module_allocations
    }

    def new_lowerer(mid: ModuleId, cm: CheckedModule) -> _Lowerer:
        source_id = module_source_ids[mid]
        return _Lowerer(
            cm,
            link,
            mid,
            source_id,
            _entry_source_text
            if mid == checked.entry_id and _entry_source_text is not None
            else cm.source_text,
            compiled.sites_by_module[mid],
            shape_builder,
            checked.resource_roots[mid],
            has_std_env=STD_ENV_ID in checked.modules,
            implied=checked.implied_constraints,
            stable_ids=_link is None or mid != checked.entry_id,
            import_peers=import_peers.get(mid, frozenset()),
        )

    for mid, cm in checked.modules.items():
        if mid in _already_linked:
            continue
        lowerer = module_lowerers[mid] = new_lowerer(mid, cm)
        lowerer.prealloc_static_symbols(cm.resolved.program.body)

    # Phase 2 — lower bodies in the loader's dependency/SCC order.
    # Type checking intentionally preserves its own presentation order, so it
    # retains the loader's reverse-topological components separately for this
    # execution-sensitive pass. Within an import cycle, the loader's stable
    # member ordering is the only valid tie-break; the entry remains last.
    ordered_mids = [
        mid
        for component in checked.import_sccs
        for mid in component
        if mid != checked.entry_id and mid not in _already_linked
    ]
    ordered_mids.append(checked.entry_id)

    executable_modules: dict[ModuleId, ExecutableModule] = {
        mid: ExecutableModule(module_id=mid, initializers=()) for mid in _already_linked
    }
    builtin_setting_defaults: dict[BuiltinVarKey | str, IrExpr] = {}
    program_configs: dict[SymbolId, tuple[tuple[HostParamKey, IrExpr], ...]] = {}
    tests: dict[int, IrTest] = {}
    host_evidence: dict[HostParamKey, HostEvidence] = {}
    resources: list[ResolvedResource] = []
    # Each library's retained IR artifact, reused or published here (the entry is never retained).
    library_artifacts: dict[ModuleId, module_cache.LoweredModule] = {}
    # With a module's resource root, the inputs its source fingerprint cannot see: unchanged
    # sources still relower when the resource or builtin declaration context differs.
    builtin_context = repr(
        (
            STD_ENV_ID in checked.modules,
            sorted(link.builtin_nominals.declared.items()),
            sorted(link.builtin_nominals.members.items()),
            sorted(link.builtin_nominals.standard_members.items()),
        )
    )
    for mid in ordered_mids:
        cm = checked.modules[mid]
        lowerer = module_lowerers[mid]
        fingerprint = checked.module_fingerprints.get(mid) if _link is None else None
        key = None
        session_cache = False
        context = f"{checked.resource_roots[mid]!r} {builtin_context}"
        if fingerprint is not None:
            key = hashlib.sha256(fingerprint + context.encode()).digest()
        elif _link is not None and mid in fresh_libraries:
            # An incomplete dependency may have been reallocated on retry.
            # Calls and loads depend on its current handles, including those used only as evidence.
            references = {
                ref.decl_node_id
                for ref in (*cm.resolved.resolution.values(), *cm.slot_resolution.values())
            } | {method.decl_node_id for method in cm.method_selections.values()}
            references.update(instance_decls(chain.from_iterable(cm.evidence.values())))
            references.update(
                instance_decls(
                    entry.evidence
                    for terms in cm.host_evidence.values()
                    for entry in terms.entries()
                )
            )
            handles = tuple(
                (node, link.decl_to_sym.get(node), link.fn_node_to_id.get(node))
                for node in sorted(references)
            ) + tuple(
                (node, link.default_body_ids.get(node))
                for node in sorted(_defaulted_members_constructed(cm, type_table))
            )
            key = hashlib.sha256(repr((context, handles)).encode()).digest()
            session_cache = True
        cached = None
        if key is not None:
            cached = (
                module_cache.load_session(cm, key, link)
                if session_cache
                else module_cache.load(key)
            )
        if cached is not None:
            if not session_cache:
                library_artifacts[mid] = cached
            cached.link_into(link)
            executable_modules[mid] = cached.module
            builtin_setting_defaults.update(cached.defaults)
            program_configs.update(cached.program_configs)
            tests.update(cached.tests)
            host_evidence.update(cached.host_evidence)
            resources.extend(cached.resources)
            continue
        body = cm.resolved.program.body
        # Host constants can introduce shared evidence before initializer assembly freezes it.
        defaults: dict[BuiltinVarKey | str, IrExpr] = {
            builtin_var_key(mid, scope_names(item.scope_path), item.name): lowerer.lower_constant(
                item.default, cm.node_types[item.default.node_id]
            )
            for item in static_items(body.items)
            if isinstance(item, BuiltinVarDecl) and item.default is not None
        }
        module_program_configs: dict[SymbolId, tuple[tuple[HostParamKey, IrExpr], ...]] = {
            link.fn_node_to_sym[item.node_id]: tuple(
                (
                    cm.program_config_targets[entry.key.node_id],
                    lowerer.lower_constant(entry.value, cm.node_types[entry.key.node_id]),
                )
                for entry in raw_entries
            )
            for _mid, _cm, item in program_funcdefs({mid: cm})
            if (raw_entries := cm.resolved.attributes.program_configs.get(item.node_id, ()))
        }
        module_tests = _lower_tests(lowerer, cm, link.fn_node_to_id)
        module_host_evidence = _lower_host_evidence(lowerer, mid, cm)
        initializers = lowerer.lower_initializers(body)
        executable_module = ExecutableModule(module_id=mid, initializers=initializers)
        executable_modules[mid] = executable_module
        builtin_setting_defaults.update(defaults)
        program_configs.update(module_program_configs)
        tests.update(module_tests)
        host_evidence.update(module_host_evidence)
        resources.extend(lowerer.resources)
        if key is not None:
            # Every allocated table uses this source version's namespace;
            # module ownership alone would also capture older REPL versions.
            seed = cm.resolved.program.node_id << 32
            artifact = module_cache.capture(
                executable_module,
                link,
                defaults,
                module_program_configs,
                module_tests,
                module_host_evidence,
                tuple(lowerer.resources),
                seed,
                seed + (1 << 32),
                dict(lowerer.field_defaults),
                lowerer.descriptor_tables,
            )
            if session_cache:
                module_cache.save_session(cm, key, artifact, link)
            else:
                module_cache.save(key, artifact)
                library_artifacts[mid] = artifact

    # Build nominals from the authoritative TypeTable declarations.
    # Aliases do not have a TypeDef, so this also excludes their
    # source spellings without comparing concatenated scope names. ``entries()``
    # yields every declaration the table retains -- including a superseded one
    # and one from an unpromoted REPL entry -- so each descriptor also records
    # whether its identity currently bears its own name path, via the same
    # name index ``TypeTable.get`` itself resolves through: an authoritative,
    # order-independent answer to "which declaration does this name mean now?"
    # that the extern boundary later uses to resolve a companion's bare/dotted
    # nominal lookup. A seeded reserved shape a standard-library declaration
    # supersedes is skipped: the source declaration is the identity the host
    # mints for that name.
    for typedef in type_table.entries():
        if _superseded_reserved(typedef, type_table):
            continue
        nominal = NominalId(typedef.decl_node_id)
        bears_name_path = (
            type_table.is_current(typedef) and typedef.decl_node_id not in inline_member_ids
        )
        if (reserved_defaults := reserved_field_defaults(typedef)) is not None:
            link.field_defaults[nominal] = reserved_defaults
        link.nominals[nominal] = nominal_descriptor(
            typedef,
            typedef.handle(),
            type_table,
            bears_name_path=bears_name_path,
            field_defaults=link.field_defaults,
            built=link.nominals,
        )

    for trait in type_table.traits():
        if trait.builtin is None or trait.members:
            source = type_table.trait_source_key(trait.decl_node_id)
            link.nominals[NominalId(trait.decl_node_id)] = trait_descriptor(
                trait,
                type_table,
                checked.implied_constraints.get(trait.decl_node_id, ()),
                bears_name_path=type_table.trait_named(source) is trait,
            )

    _add_builtin_nominals(link.nominals, type_table, link.field_defaults)

    # Generic declarations live outside program_type_table. Runtime nominal
    # identity erases type arguments, so register each generic template once.
    # Field/variant NAMES are read directly off the registered TypeDef (never
    # instantiated — a generic template has no concrete type_args).
    # ``bears_name_path`` compares the identity being registered against the
    # one ``generic_typedef``'s NAME lookup landed on, which is exactly the
    # name-index answer ``TypeTable.is_current`` gives for a non-generic
    # declaration above. Inline members remain excluded just as they are in
    # that pass, because a generic member also appears in this template loop.
    for cm in checked.modules.values():
        for generic in cm.type_env.all_generic_types().values():
            typ = generic.template
            nominal = NominalId(typ.decl_id)
            generic_typedef = type_table.named(typ.module_id, typ.name, typ.scope_path)
            bears_name_path = (
                generic_typedef.decl_node_id == typ.decl_id and typ.decl_id not in inline_member_ids
            )
            link.nominals[nominal] = nominal_descriptor(
                generic_typedef,
                typ,
                type_table,
                bears_name_path=bears_name_path,
                field_defaults=link.field_defaults,
                built=link.nominals,
            )

    _add_missing_enum_member_descriptors(link.nominals, type_table, link.field_defaults)
    _add_missing_exception_base_descriptors(link.nominals, type_table, link.field_defaults)

    # Inventory every declaration, including ones without defaults and ones
    # retained from earlier REPL entries, so structural validation can verify
    # the module, scope path, and name of each structured host-backed key.
    builtin_var_declarations = frozenset(
        builtin_var_key(mid, scope_names(item.scope_path), item.name)
        for mid, checked_module in checked.modules.items()
        for item in static_items(checked_module.resolved.program.body.items)
        if isinstance(item, BuiltinVarDecl)
    )

    _add_exception_field_encodes(link.exception_field_encodes, link.nominals, shape_builder)
    live_functions, live_symbols = _live_functions_and_symbols(link, executable_modules)
    program_symbols = {
        item.node_id: link.fn_node_to_sym[item.node_id]
        for _mid, _cm, item in program_funcdefs(checked.modules)
    }
    param_bindings, function_param_bindings, param_decoders, param_spans = _param_tables(
        checked.modules, link.decl_to_sym, link.fn_node_to_id, shape_builder, label
    )
    # Built first: the type terms its evidence takes join the program's tables.
    shows = exception_shows(
        link.nominals,
        type_table,
        checked.implied_constraints,
        link.decl_to_sym.__getitem__,
        link.fn_node_to_id.__getitem__,
        DescriptorRegistry(shape_builder, link.descriptor_tables, DescriptorTables()),
    )
    program = ExecutableProgram(
        entry_module=checked.entry_id,
        modules=executable_modules,
        symbols=live_symbols,
        nominals=dict(link.nominals),
        sources=dict(link.sources),
        functions=live_functions,
        program_symbols=program_symbols,
        program_functions={
            symbol: link.fn_node_to_id[node_id] for node_id, symbol in program_symbols.items()
        },
        synthetic_main_symbol=next(
            (
                link.fn_node_to_sym[item.node_id]
                for item in static_items(
                    checked.modules[checked.entry_id].resolved.program.body.items
                )
                if isinstance(item, FuncDef) and item.is_synthetic
            ),
            None,
        ),
        program_signatures=_program_signatures(
            checked.modules, link.fn_node_to_sym, shape_builder, label
        ),
        param_bindings=param_bindings,
        function_param_bindings=function_param_bindings,
        param_decoders=param_decoders,
        param_spans=param_spans,
        host_evidence=host_evidence,
        resources=tuple(resources),
        type_descriptors=dict(link.descriptor_tables.descriptors),
        descriptor_templates=dict(link.descriptor_tables.templates),
        nominal_shapes=dict(link.descriptor_tables.shapes),
        nominal_facts={
            nominal: shape_builder.world.facts[nominal] for nominal in link.descriptor_tables.shapes
        },
        builtin_nominals=link.builtin_nominals,
        builtin_var_declarations=builtin_var_declarations,
        exception_field_encodes=dict(link.exception_field_encodes),
        exception_shows=shows,
        builtin_setting_defaults=builtin_setting_defaults,
        program_configs=program_configs,
        tests=tests,
        parse_definitions={
            symbol: definition
            for symbol, definition in link.parse_definitions.items()
            if symbol in live_symbols
        },
    )
    if self_validation_enabled():
        _validate(program, library_artifacts, checked.module_dependencies, link, _already_linked)
    return program


def _validate(
    program: ExecutableProgram,
    library_artifacts: Mapping[ModuleId, module_cache.LoweredModule],
    dependencies: Mapping[ModuleId, tuple[ModuleId, ...]],
    link: _LinkState,
    already_linked: frozenset[ModuleId],
) -> None:
    """Self-validate *program*, walking each library's IR once per set of artifacts it reads.

    A library artifact's key covers every source its IR can read, its dependencies'. Linked
    with the same dependency artifacts as in an earlier, accepted program, it reads identical
    tables, so it is not walked again. Nor is any that a REPL session's earlier entries
    validated while the entry links no library, as all are *already_linked*.
    """
    readable: dict[ModuleId, tuple[module_cache.LoweredModule, ...]] = {}
    for mid in library_artifacts:
        reads = tuple(library_artifacts[d] for d in dependencies[mid] if d in library_artifacts)
        if len(reads) == len(dependencies[mid]):
            readable[mid] = reads
    libraries = frozenset(program.modules) - {program.entry_module}
    validated = frozenset(
        mid for mid, reads in readable.items() if ir_validated_with(library_artifacts[mid], reads)
    )
    if libraries <= already_linked:
        validated |= link.validated_libraries & libraries
    validate_ir(program, deep=True, validated_modules=validated)
    for mid, reads in readable.items():
        if mid not in validated:
            retain_ir_validated_with(library_artifacts[mid], reads)
    link.validated_libraries = libraries
