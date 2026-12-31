"""Incremental lowering support for the AgL REPL.

A session owns one :class:`LinkImage`. Each entry links into it only what it adds, so the
symbols, functions and closures of earlier entries and of linked library modules stay valid.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, cast

from agnette.agl.ir.ids import FunctionId, SymbolId
from agnette.agl.ir.program import ExecutableProgram, ValueDescriptors
from agnette.agl.lower.lowerer import InitializerOrigin, _LinkState
from agnette.agl.matchcompile import MatchCompiledProgram
from agnette.agl.modules.ids import ModuleId
from agnette.agl.semantics.evidence import instance_decls
from agnette.agl.semantics.types import iter_nominal_types
from agnette.agl.syntax.nodes import (
    Binder,
    Declaration,
    EnumDef,
    ExceptionDef,
    FuncDef,
    InfixDecl,
    InstanceDeclaration,
    Item,
    LetDecl,
    RecordDef,
    ScopedDeclaration,
    ScopeRegion,
    TraitDef,
    TypeAlias,
    UseDecl,
    VarDecl,
    VariantDef,
    scope_names,
    static_items,
)

if TYPE_CHECKING:
    from agnette.agl.artifact_cache import Sources
    from agnette.agl.semantics.type_table import DeclKey, TypeDef
    from agnette.agl.semantics.types import Type
    from agnette.agl.typecheck.env import CheckedModule
    from agnette.agl.typecheck.program import TypeLabeller

__all__ = [
    "LinkImage",
    "LoweredReplEntry",
    "ReplPromotionPlan",
    "lower_repl_program",
]


@dataclass(slots=True)
class LinkImage:
    """Persistent linker allocation and metadata image for one REPL session."""

    _state: _LinkState = field(default_factory=_LinkState)
    _linked_modules: set[ModuleId] = field(default_factory=set)
    _linked_sources: dict[ModuleId, Sources] = field(default_factory=dict)

    def symbol_for_decl(self, decl_node_id: int) -> SymbolId | None:
        return self._state.decl_to_sym.get(decl_node_id)

    def symbol_of(self, decl_node_id: int) -> SymbolId:
        return self._state.decl_to_sym[decl_node_id]

    def descriptors(self) -> ValueDescriptors:
        """Return the accumulated nominal/function descriptor view for rendering.

        Reflects every declaration promoted so far this session -- the same
        cumulative tables a fresh entry's own ``ExecutableProgram`` carries --
        so a live value read back from a persisted frame (e.g. ``:bindings``)
        renders correctly regardless of which entry produced it.
        """
        return ValueDescriptors(
            nominals=self._state.nominals,
            functions=self._state.functions,
            exception_field_encodes=self._state.exception_field_encodes,
        )

    def function_of(self, decl_node_id: int) -> FunctionId:
        return self._state.fn_node_to_id[decl_node_id]

    def mark_linked(
        self, module_ids: "Iterable[ModuleId]", sources: Mapping[ModuleId, Sources] | None = None
    ) -> None:
        """Record initialized library modules as persistently linked.

        The REPL calls this together with caching the matching ``LoadedModule``
        objects, either after full entry success or for the dependency-complete
        library subset left by a partially failed run. An incomplete module is
        never marked linked with fresh declaration IDs that a later reload
        would replace.
        """
        module_ids = tuple(module_ids)
        self._linked_modules.update(module_ids)
        if sources is not None:
            self._linked_sources.update((mid, sources[mid]) for mid in module_ids if mid in sources)

    def snapshot_state(self) -> _LinkState:
        """Return an independent rollback snapshot of incremental linker state.

        Delegates to ``_LinkState.snapshot()``, defined beside that
        dataclass's own field list so a newly added field is copied by the
        same edit that adds it.
        """
        return self._state.snapshot()

    def restore_state(self, snapshot: _LinkState) -> None:
        self._state = snapshot


@dataclass(frozen=True, slots=True)
class ReplPromotionPlan:
    """Relate source declarations to the entry initializers that complete them.

    Function closures execute in a leading initializer group even when their declarations
    appear later in source. Non-function source declarations become eligible when execution
    reaches their source-order initializer frontier. This makes partial REPL promotion depend
    on completed IR initializers rather than diagnostic source locations. A source item with
    several initializers (one that a shared-instance static takes the origin of) completes with
    the last of them. A trait, member-bearing or not, is hoisted like a function: it is
    eligible wherever it is declared. Runtime references into imported modules are retained
    separately so promotion can require the owning modules to be available.
    """

    source_declaration_ids: tuple[frozenset[int], ...]
    initializers: tuple[InitializerOrigin, ...]
    declaration_dependencies: Mapping[int, frozenset[int]]
    imported_module_dependencies: Mapping[int, frozenset[ModuleId]]
    scope_region_source_indices: Mapping[tuple[str, ...], tuple[int, ...]]
    use_declaration_source_indices: Mapping[int, int]
    hoisted_declaration_ids: frozenset[int] = frozenset()

    def _source_frontier(self, completed_initializer_indices: Collection[int]) -> int:
        completed_indices = set(completed_initializer_indices)
        return min(
            (
                origin.source_index
                for index, origin in enumerate(self.initializers)
                if index not in completed_indices and not origin.is_function
            ),
            default=len(self.source_declaration_ids),
        )

    def completed_scope_region_paths(
        self, completed_initializer_indices: Collection[int]
    ) -> frozenset[tuple[str, ...]]:
        """Return explicit regions reached before the failed source frontier."""
        frontier = self._source_frontier(completed_initializer_indices)
        return frozenset(
            path
            for path, indices in self.scope_region_source_indices.items()
            if any(index <= frontier for index in indices)
        )

    def completed_use_declaration_ids(
        self, completed_initializer_indices: Collection[int]
    ) -> frozenset[int]:
        """Return use declarations reached before the failed source frontier."""
        frontier = self._source_frontier(completed_initializer_indices)
        return frozenset(
            node_id
            for node_id, source_index in self.use_declaration_source_indices.items()
            if source_index <= frontier
        )

    def completed_declaration_ids(
        self,
        completed_initializer_indices: Collection[int],
        available_module_ids: Collection[ModuleId],
    ) -> frozenset[int]:
        """Return declarations whose local and imported dependencies are available.

        Imported runtime references are safe only when their owning library
        module initialized completely or was already retained by the session.
        """
        completed_indices = set(completed_initializer_indices)
        completed: set[int] = set(self.hoisted_declaration_ids)
        unfinished = {
            origin.source_index
            for index, origin in enumerate(self.initializers)
            if index not in completed_indices
        }
        for index in sorted(completed_indices):
            source_index = self.initializers[index].source_index
            if source_index not in unfinished:
                completed.update(self.source_declaration_ids[source_index])
        source_frontier = self._source_frontier(completed_indices)
        for declaration_ids in self.source_declaration_ids[:source_frontier]:
            completed.update(declaration_ids)

        dependencies = self.declaration_dependencies
        available_modules = set(available_module_ids)
        while unsafe := {
            declaration_id
            for declaration_id in completed
            if dependencies[declaration_id] - completed
            or self.imported_module_dependencies[declaration_id] - available_modules
        }:
            completed.difference_update(unsafe)
        return frozenset(completed)


@dataclass(frozen=True, slots=True)
class LoweredReplEntry:
    """One entry linked into a persistent image.

    ``trailing_expression`` is the initializer index whose value the REPL echoes
    for a bare expression. ``promotion_plan`` maps completed entry initializers
    to declarations that may persist after a runtime failure.
    """

    program: ExecutableProgram
    trailing_expression: int | None
    promotion_plan: ReplPromotionPlan


def _item_declaration_ids(item: Item) -> frozenset[int]:
    """Return session-promotable declaration ids introduced by one leaf source item.

    Called only on the flattened, region-transparent sequence ``static_items``
    produces — the same one lowering assigns source indices over — so a
    region's own declaration ids come from its members individually, never
    from the region node itself.
    """
    if isinstance(item, (LetDecl, VarDecl)):
        return frozenset() if item.name == "_" else frozenset({item.node_id})
    if isinstance(item, (ScopedDeclaration, InfixDecl)):
        return frozenset({item.node_id})
    return frozenset()


def _nominal_dependencies(
    typ: "Type", nominal_dependency_ids: Mapping[int, int], entry_id: ModuleId
) -> set[int]:
    """Map nominal identities in *typ* to their promotable source declarations.

    Only a nominal declared by the entry module itself is promotable; one from a
    library module travels with that module's retained image instead.
    """
    return {
        nominal_dependency_ids[nominal.decl_id]
        for nominal in iter_nominal_types(typ)
        if nominal.module_id == entry_id and nominal.decl_id in nominal_dependency_ids
    }


def _nominal_typedef(
    item: EnumDef | ExceptionDef | RecordDef, checked: "CheckedModule"
) -> "TypeDef":
    """Return the declaration table entry of one of *checked*'s nominal definitions."""
    return cast(
        "TypeDef",
        checked.type_env.type_table.get(
            checked.module_id,
            item.name,
            scope_names(item.scope_path),
        ),
    )


def _declaration_dependencies(
    item: Item,
    checked: "CheckedModule",
    entry_declaration_ids: frozenset[int],
    nominal_dependency_ids: Mapping[int, int],
    nonnominal_declaration_ids: Mapping["DeclKey", int],
    library_module_ids: Collection[ModuleId],
) -> tuple[frozenset[int], frozenset[ModuleId]]:
    """Return local declaration and imported runtime dependencies of one leaf item.

    Called only on the flattened, region-transparent sequence ``static_items``
    produces, so *item* is never a ``ScopeRegion`` itself. Imported nominal
    types are metadata dependencies rather than module-initialization dependencies;
    imported bindings, methods and instance evidence require their module's runtime image.
    A type name depends on the entry alias or trait scope selected for it
    (*nonnominal_declaration_ids*, keyed by declaration).
    """
    from agnette.agl.syntax.nodes import ElseSentinel
    from agnette.agl.syntax.types import AppliedT, NameT
    from agnette.agl.syntax.visitor import walk

    dependencies: set[int] = set()
    imported_modules: set[ModuleId] = set()

    def require_runtime(decl_node_id: int, module_id: ModuleId) -> None:
        if decl_node_id in entry_declaration_ids:
            dependencies.add(decl_node_id)
        elif module_id in library_module_ids:
            imported_modules.add(module_id)

    def collect(node: object) -> None:
        if isinstance(node, ElseSentinel):
            return
        node_id = cast(Item, node).node_id
        if isinstance(node, (AppliedT, NameT)):
            key = checked.type_env.type_name_declaration(node)
            nonnominal_id = None if key is None else nonnominal_declaration_ids.get(key)
            if nonnominal_id is not None:
                dependencies.add(nonnominal_id)
        binding = checked.binding_for(node_id)
        if binding is not None:
            require_runtime(binding.decl_node_id, binding.module_id)
        method = checked.method_selection_for(node_id)
        if method is not None:
            require_runtime(method.decl_node_id, method.module_id)
        for decl_node_id in instance_decls(checked.evidence.get(node_id, ())):
            instance = checked.type_env.type_table.instance_declared_at(decl_node_id)
            assert instance is not None
            require_runtime(decl_node_id, instance.module_id)
        constructor = checked.constructor_ref_for(node_id)
        if constructor is not None and constructor.owner_decl_node_id in entry_declaration_ids:
            dependencies.add(constructor.owner_decl_node_id)
        typ = checked.node_types.get(node_id)
        if typ is not None:
            dependencies.update(
                _nominal_dependencies(typ, nominal_dependency_ids, checked.module_id)
            )

    walk(item, collect)
    # A trait's members are signatures like a function's, and its supertrait arguments
    # are types it names.
    signed_functions = (
        item.members if isinstance(item, TraitDef) else (item,) if isinstance(item, FuncDef) else ()
    )
    for function in signed_functions:
        signature = checked.type_env.function_signature_of(function.node_id)
        for parameter in signature.params:
            dependencies.update(
                _nominal_dependencies(parameter.type, nominal_dependency_ids, checked.module_id)
            )
        dependencies.update(
            _nominal_dependencies(signature.result, nominal_dependency_ids, checked.module_id)
        )
    if isinstance(item, TraitDef):
        trait = checked.type_env.type_table.trait_declared_at(item.node_id)
        assert trait is not None
        for supertrait in trait.supertraits:
            dependencies.update(
                _nominal_dependencies(supertrait, nominal_dependency_ids, checked.module_id)
            )
    if isinstance(item, InstanceDeclaration):
        instance = checked.type_env.type_table.instance_declared_at(item.node_id)
        assert instance is not None
        for provided in (instance.head, *(spec.trait for spec in instance.context)):
            dependencies.update(
                _nominal_dependencies(provided, nominal_dependency_ids, checked.module_id)
            )
    if isinstance(item, (EnumDef, ExceptionDef, RecordDef)):
        typedef = _nominal_typedef(item, checked)
        for _, field_type in typedef.fields:
            dependencies.update(
                _nominal_dependencies(field_type, nominal_dependency_ids, checked.module_id)
            )
        for member in typedef.members:
            dependencies.update(
                _nominal_dependencies(member, nominal_dependency_ids, checked.module_id)
            )
            for field_type in checked.type_env.type_table.record_fields(member).values():
                dependencies.update(
                    _nominal_dependencies(field_type, nominal_dependency_ids, checked.module_id)
                )
        if typedef.base is not None:
            base_typedef = checked.type_env.type_table.typedef_of(typedef.base)
            if (
                base_typedef.module_id == checked.module_id
                and base_typedef.decl_node_id in nominal_dependency_ids
            ):
                dependencies.add(nominal_dependency_ids[base_typedef.decl_node_id])
    if isinstance(item, TypeAlias):
        alias_template = checked.type_env.declared_type_template(
            checked.module_id,
            item.name,
            scope_path=scope_names(item.scope_path),
        )
        dependencies.update(
            _nominal_dependencies(
                alias_template.template, nominal_dependency_ids, checked.module_id
            )
        )
    return frozenset(dependencies), frozenset(imported_modules)


def _promotion_plan(
    checked: "CheckedModule",
    initializer_origins: tuple[InitializerOrigin, ...],
    library_module_ids: Collection[ModuleId],
) -> ReplPromotionPlan:
    """Consume lowering's origins and add dependency-safe promotion metadata.

    Walks the same flattened, region-transparent sequence lowering assigns
    source indices over (``static_items``), so ``source_declaration_ids`` lines
    up with ``InitializerOrigin.source_index`` member for member rather than
    region for region.
    """
    leaf_items = tuple(static_items(checked.resolved.program.body.items))
    source_declaration_ids = tuple(_item_declaration_ids(item) for item in leaf_items)
    entry_declaration_ids = frozenset().union(*source_declaration_ids, frozenset())
    use_declaration_source_indices = {
        item.node_id: index for index, item in enumerate(leaf_items) if isinstance(item, UseDecl)
    }
    # A top-level nominal handle promotes with its own source item. Synthetic
    # inline-member records promote with their EnumDef owner instead, so a
    # function mentioning ``E::A`` cannot survive without ``E``.
    nominal_dependency_ids: dict[int, int] = {}
    for item in leaf_items:
        if not isinstance(item, (EnumDef, ExceptionDef, RecordDef)):
            continue
        typedef = _nominal_typedef(item, checked)
        nominal_dependency_ids[typedef.decl_node_id] = item.node_id
        if isinstance(item, EnumDef):
            for source_member, member_handle in zip(item.members, typedef.members, strict=True):
                if isinstance(source_member, VariantDef):
                    nominal_dependency_ids[member_handle.decl_id] = item.node_id
    # An alias declares no nominal type and a trait has no nominal identity here,
    # so retain their syntactic declaration dependency separately from nominal identity.
    nonnominal_declaration_ids: dict[DeclKey, int] = {
        (checked.module_id, scope_names(item.scope_path), item.name): (item.node_id)
        for item in leaf_items
        if isinstance(item, TypeAlias | TraitDef)
    }
    region_indices: dict[tuple[str, ...], list[int]] = {}
    source_index = 0

    def collect_regions(items: tuple[Item, ...], parent: tuple[str, ...] = ()) -> None:
        nonlocal source_index
        for item in items:
            if isinstance(item, ScopeRegion):
                path = (*parent, item.segment.name)
                region_indices.setdefault(path, []).append(source_index)
                collect_regions(cast(tuple[Item, ...], item.items), path)
            else:
                source_index += 1

    collect_regions(checked.resolved.program.body.items)
    declaration_dependencies: dict[int, frozenset[int]] = {}
    imported_module_dependencies: dict[int, frozenset[ModuleId]] = {}
    for item, declaration_ids in zip(leaf_items, source_declaration_ids, strict=True):
        if not declaration_ids:
            continue
        item_dependencies, imported_modules = _declaration_dependencies(
            item,
            checked,
            entry_declaration_ids,
            nominal_dependency_ids,
            nonnominal_declaration_ids,
            library_module_ids,
        )
        for declaration_id in declaration_ids:
            declaration_dependencies[declaration_id] = item_dependencies - {declaration_id}
            imported_module_dependencies[declaration_id] = imported_modules
    return ReplPromotionPlan(
        source_declaration_ids=source_declaration_ids,
        initializers=initializer_origins,
        declaration_dependencies=MappingProxyType(declaration_dependencies),
        imported_module_dependencies=MappingProxyType(imported_module_dependencies),
        scope_region_source_indices=MappingProxyType(
            {path: tuple(indices) for path, indices in region_indices.items()}
        ),
        use_declaration_source_indices=MappingProxyType(use_declaration_source_indices),
        hoisted_declaration_ids=frozenset(
            item.node_id for item in leaf_items if isinstance(item, TraitDef)
        ),
    )


def lower_repl_program(
    compiled: MatchCompiledProgram,
    *,
    image: LinkImage,
    source_text: str,
    label_type: TypeLabeller | None = None,
    sources: Mapping[ModuleId, Sources] | None = None,
) -> LoweredReplEntry:
    """Incrementally link a match-compiled module graph into a REPL image.

    *label_type* names host parameter types, as for :func:`lower_program`.
    """
    from agnette.agl.lower.program import lower_program

    # NOTE: ``image._linked_modules`` is intentionally NOT updated here. Linking
    # a module allocates persistent IDs, but evaluation still determines which
    # modules initialized completely. The session calls ``LinkImage.mark_linked``
    # together with caching exactly that completed library set.
    program = lower_program(
        compiled,
        _link=image._state,
        _already_linked=frozenset(
            mid
            for mid in image._linked_modules
            if sources is None
            or (
                mid in sources
                and mid in image._linked_sources
                and sources[mid].version == image._linked_sources[mid].version
            )
        ),
        _entry_source_text=source_text,
        label_type=label_type,
    )
    checked = compiled.checked
    entry = checked.modules[checked.entry_id].resolved.program
    # An item-less entry (no prelude, nothing but attributes) has no trailing expression.
    marker = (
        len(program.modules[program.entry_module].initializers) - 1
        if entry.body.items
        and not isinstance(entry.body.items[-1], (Binder, Declaration, ScopeRegion))
        else None
    )
    return LoweredReplEntry(
        program=program,
        trailing_expression=marker,
        promotion_plan=_promotion_plan(
            checked.modules[checked.entry_id],
            image._state.initializer_origins[program.entry_module],
            frozenset(checked.modules) - {checked.entry_id},
        ),
    )
