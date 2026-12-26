"""Reusable module artifacts in memory and across CLI processes.

Resolution, checking, and match compilation retain each module alongside its
transitive import/export dependencies and the sources of program-wide builtin
types. Memory hits require identical loaded sources; disk hits validate
source-derived identities and the compiler version. Modules sharing a source
set share a persisted stage artifact. Restored stages anchor their provenance
to the current compilation.

Checked modules publish closed type and function interfaces for importers.
The lowerer keys IR by its own resource and contract context. Entry modules are
never retained; non-entry cycle members may be retained against the exact entry
source. Runtime state and companion callables are never cached here.
"""

from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, cast

from agnette.agl import artifact_serialization
from agnette.agl.modules.ids import ModuleId
from agnette.agl.syntax.nodes import TypeNamespaceDeclaration, static_items

if TYPE_CHECKING:
    from agnette.agl.lower.module import LoweredModule
    from agnette.agl.matchcompile import CachedModuleSites, ModuleSitesImage
    from agnette.agl.modules.loader import LoadedModule, ModuleGraph
    from agnette.agl.scope.program import (
        ResolvedModule,
        _LibraryTables,
        _ModuleExports,
        _ModuleTables,
    )
    from agnette.agl.typecheck.env import CheckedModule, CheckedModuleImage, EnvironmentFacts
    from agnette.agl.typecheck.program import _PreparedProgram

# One entry per module per distinct set of sources a process compiles against.
# A standard library is a few dozen modules and a project rarely many more, so
# this holds several of both at once while staying a fixed, small amount of
# retained memory.
_CAPACITY = 1024
# Source versions kept per module: compilations alternating between copies of
# one library (a project's and an installed one, say) each keep their own.
_VERSIONS = 4


# The objects a stage anchors, beyond the sources' programs, for one group of modules.
_Anchored = Callable[[tuple["ModuleId", ...]], list[object]]

# Each wildcard prefix some modules import or export, with the modules it expanded to.
_Expansions = tuple[tuple[tuple[str, ...], tuple[ModuleId, ...]], ...]


@dataclass(frozen=True, slots=True, eq=False)
class Sources:
    """Ordered source identities, keeping their objects alive for comparison.

    ``expansions`` are those of the wildcards in ``modules``, which their
    sources alone do not determine.
    """

    modules: tuple[LoadedModule, ...] = ()
    expansions: _Expansions = ()
    version: tuple[tuple[int, ...], _Expansions] = field(init=False)

    def __post_init__(self) -> None:
        identities: tuple[int, ...] = tuple(id(module) for module in self.modules)
        object.__setattr__(self, "version", (identities, self.expansions))

    def __iter__(self) -> Iterator[LoadedModule]:
        return iter(self.modules)


_EMPTY_SOURCES = Sources()


@dataclass(frozen=True, slots=True)
class _Entry[V]:
    """One retained artifact and the loaded modules its derivation could read."""

    sources: Sources
    artifact: V


class _ArtifactStore[V, K]:
    """A bounded, least-recently-used store of one pass's artifacts.

    It holds up to *capacity* keys, each with up to :data:`_VERSIONS` source
    versions, both evicted least recently used first.

    A store's memory form and its disk form need not coincide: the ``expected``
    type :func:`_served` validates a restored payload against, and the
    ``disk_form`` :func:`_retain` writes, are the two halves of one contract
    each owning function states together (see :func:`retained_checked_modules`
    and :func:`retain_checked_modules`, whose disk form is a data-only image).
    """

    def __init__(self, *, capacity: int = _CAPACITY, kind: str = "", persist: bool = True) -> None:
        self.kind = kind
        # Whether this store also reads and writes the disk cache. A store of
        # artifacts cheap to rebuild from ones already persisted keeps to
        # memory: a disk round trip would cost more than it saves.
        self.persist = persist
        self._capacity = capacity
        # Per key, its versions by :attr:`Sources.version`. An entry keeps its
        # sources alive, so no other object can take over their identities.
        self._entries: OrderedDict[
            K, OrderedDict[tuple[tuple[int, ...], _Expansions], _Entry[V]]
        ] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: K, sources: Sources) -> V | None:
        """Return the artifact retained under *key* for exactly *sources*."""
        with self._lock:
            versions = self._entries.get(key)
            if versions is None:
                return None
            entry = versions.get(sources.version)
            if entry is None:
                return None
            versions.move_to_end(sources.version)
            self._entries.move_to_end(key)
            return entry.artifact

    def put(self, key: K, sources: Sources, artifact: V) -> None:
        """Retain *artifact* under *key* for as long as *sources* stay identical."""
        with self._lock:
            versions = self._entries.setdefault(key, OrderedDict())
            versions[sources.version] = _Entry(sources, artifact)
            versions.move_to_end(sources.version)
            while len(versions) > _VERSIONS:
                versions.popitem(last=False)
            self._entries.move_to_end(key)
            while len(self._entries) > self._capacity:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


# What one graph's retainable modules were derived from, shared by every pass.
RetainedSources = Mapping["ModuleId", Sources]


class _SourceGroups(Mapping[ModuleId, Sources]):
    """A graph's source sets and their immutable disk-artifact grouping."""

    def __init__(self, sources: dict[ModuleId, Sources]) -> None:
        self._sources = sources
        self.groups = _groups(sources)

    def __getitem__(self, key: ModuleId) -> Sources:
        return self._sources[key]

    def __iter__(self) -> Iterator[ModuleId]:
        return iter(self._sources)

    def __len__(self) -> int:
        return len(self._sources)


_DECLARATIONS: _ArtifactStore["_ModuleTables", ModuleId] = _ArtifactStore(persist=False)
_EXPORTS: _ArtifactStore["_ModuleExports", ModuleId] = _ArtifactStore(persist=False)
_RESOLVED: _ArtifactStore["ResolvedModule", ModuleId] = _ArtifactStore(kind="scope")
# Holds full CheckedModule objects for in-process reuse; a disk-served entry
# is a data-only CheckedModuleImage until check_program rehydrates and retains
# the full object (see retained_checked_modules / retain_checked_modules).
_CHECKED: _ArtifactStore["CheckedModule | CheckedModuleImage", ModuleId] = _ArtifactStore(
    kind="checked"
)
_SITES: _ArtifactStore["ModuleSitesImage", ModuleId] = _ArtifactStore(kind="matches")
# Header preparation replays onto an environment the current compilation built,
# so its facts are only worth keeping while the objects they name are still
# live in this process -- memory only.
_HEADERS: _ArtifactStore["EnvironmentFacts", ModuleId] = _ArtifactStore(persist=False)


_LOWERED: _ArtifactStore["LoweredModule", bytes] = _ArtifactStore()


def retained_lowered_module(key: bytes) -> LoweredModule | None:
    """Return linked module data retained under its full compilation identity."""
    return _LOWERED.get(key, _EMPTY_SOURCES)


def retain_lowered_module(key: bytes, module: LoweredModule) -> None:
    """Keep immutable module IR for subsequent compilations in this process."""
    _LOWERED.put(key, _EMPTY_SOURCES, module)


# Library IR a program's self-validation accepted, keyed by the identities of its artifact
# and its dependencies' artifacts; each entry keeps them alive, so no other object can take
# over their identities.
_VALIDATED_IR: _ArtifactStore[tuple[LoweredModule, ...], tuple[int, frozenset[int]]] = (
    _ArtifactStore(persist=False)
)


def _validated_ir_key(
    module: LoweredModule, dependencies: tuple[LoweredModule, ...]
) -> tuple[int, frozenset[int]]:
    return id(module), frozenset(map(id, dependencies))


def ir_validated_with(module: LoweredModule, dependencies: tuple[LoweredModule, ...]) -> bool:
    """Whether a program linking *module* with *dependencies* already validated its IR.

    Its IR reads only tables these artifacts determine, so it holds again.
    """
    return _VALIDATED_IR.get(_validated_ir_key(module, dependencies), _EMPTY_SOURCES) is not None


def retain_ir_validated_with(
    module: LoweredModule, dependencies: tuple[LoweredModule, ...]
) -> None:
    """Record that a program linking *module* with *dependencies* validated its IR."""
    _VALIDATED_IR.put(
        _validated_ir_key(module, dependencies), _EMPTY_SOURCES, (module, *dependencies)
    )


# The type-checking preparation of a program's imports, keyed by the identities of their
# checked modules; each entry keeps them alive. A preparation holds a whole type table, so
# fewer are kept than per-module artifacts.
_PREPARED_LIBRARIES: _ArtifactStore[
    tuple[_PreparedProgram, tuple[CheckedModule, ...]], frozenset[int]
] = _ArtifactStore(capacity=64, persist=False)


def retained_library_preparation(libraries: tuple[CheckedModule, ...]) -> _PreparedProgram | None:
    """Return the preparation of exactly *libraries*, reused unchanged, if retained."""
    found = _PREPARED_LIBRARIES.get(frozenset(map(id, libraries)), _EMPTY_SOURCES)
    return None if found is None else found[0]


def retain_library_preparation(
    libraries: tuple[CheckedModule, ...], prepared: _PreparedProgram
) -> None:
    """Retain the preparation of *libraries*, a function of them alone, for later programs."""
    _PREPARED_LIBRARIES.put(frozenset(map(id, libraries)), _EMPTY_SOURCES, (prepared, libraries))


# Source groups of graphs whose entry declares no builtin type, keyed by the identities and
# edges of their other modules in graph order and the graph's wildcard expansions: nothing
# imports an entry, so the groups are a function of those alone. Each entry keeps the
# modules alive.
_LIBRARY_SOURCES: _ArtifactStore[
    tuple[_SourceGroups, tuple[LoadedModule, ...]],
    tuple[
        tuple[int, ...],
        tuple[tuple[ModuleId, ...], ...],
        frozenset[tuple[tuple[str, ...], tuple[ModuleId, ...]]],
    ],
] = _ArtifactStore(capacity=64, persist=False)


def _declares_builtin_type(module: LoadedModule) -> bool:
    return any(
        isinstance(item, TypeNamespaceDeclaration) and item.is_builtin
        for item in static_items(module.program.body.items)
    )


def retained_module_sources(graph: ModuleGraph) -> RetainedSources:
    """Return, per retainable module, everything its artifacts could read.

    Besides its import/export closure, checking can read builtin types declared
    anywhere in the program, including in the entry or a sibling import.

    Source identities and disk-artifact groups are shared across passes, cycle
    members, and graphs over the same libraries. The memo belongs to the graph,
    so replacing a graph resets it.
    """
    if graph._retained_sources is not None:
        return graph._retained_sources
    libraries = tuple(loaded for mid, loaded in graph.modules.items() if mid != graph.entry_id)
    key = (
        tuple(map(id, libraries)),
        tuple(graph.adjacency.get(loaded.module_id, ()) for loaded in libraries),
        frozenset(graph.wildcard_targets.items()),
    )
    shareable = not _declares_builtin_type(graph.modules[graph.entry_id])
    found = _LIBRARY_SOURCES.get(key, _EMPTY_SOURCES) if shareable else None
    if found is not None:
        retained = found[0]
    else:
        retained = _module_sources(graph)
        if shareable:
            _LIBRARY_SOURCES.put(key, _EMPTY_SOURCES, (retained, libraries))
    object.__setattr__(graph, "_retained_sources", retained)
    return retained


def dependency_sources(graph: ModuleGraph) -> dict[ModuleId, Sources]:
    """Return dependency identities and wildcard expansions for every module."""
    return {
        mid: Sources(closure, wildcard_expansions(graph, closure))
        for mid, closure in graph.dependency_closures().items()
    }


def wildcard_expansions(graph: ModuleGraph, modules: tuple[LoadedModule, ...]) -> _Expansions:
    """Return the expansions used by the given loaded modules."""
    prefixes = {
        decl.module_path
        for module in modules
        for decls in (module.imports, module.export_decls)
        for decl in decls
        if decl.wildcard
    }
    return tuple((prefix, graph.wildcard_targets[prefix]) for prefix in sorted(prefixes))


def _module_sources(graph: ModuleGraph) -> _SourceGroups:
    closures = graph.dependency_closures()
    builtin_dependencies = {
        dependency.module_id
        for mid, loaded in graph.modules.items()
        if _declares_builtin_type(loaded)
        for dependency in closures[mid]
    }

    def by_segments(mid: ModuleId) -> tuple[str, ...]:
        return mid.segments

    by_closure: dict[int, Sources] = {}
    sources: dict[ModuleId, Sources] = {}
    for module_id, loaded in graph.modules.items():
        if loaded.path is None or module_id == graph.entry_id:
            continue
        closure = closures[module_id]
        shared = by_closure.get(id(closure))
        if shared is None:
            extra = builtin_dependencies.difference(module.module_id for module in closure)
            modules = closure + tuple(graph.modules[mid] for mid in sorted(extra, key=by_segments))
            shared = Sources(modules, wildcard_expansions(graph, modules))
            by_closure[id(closure)] = shared
        sources[module_id] = shared
    return _SourceGroups(sources)


def retained_module_declarations(module: LoadedModule) -> _ModuleTables | None:
    """Reuse immutable declaration metadata for the same loaded module."""
    return _DECLARATIONS.get(module.module_id, Sources((module,)))


def retain_module_declarations(module: LoadedModule, tables: _ModuleTables) -> None:
    """Keep syntax-derived declaration metadata in memory only."""
    _DECLARATIONS.put(module.module_id, Sources((module,)), tables)


_LibraryTablesKey = tuple[
    ModuleId, tuple[int, ...], frozenset[tuple[tuple[str, ...], tuple[ModuleId, ...]]]
]

# The whole-program tables of a graph's modules other than its entry, keyed by its entry id,
# its modules' identities in graph order (the entry's place marked by 0) and its wildcard
# expansions, which import targets follow; the tables are otherwise per module.
# Each entry keeps the modules alive.
_LIBRARY_TABLES: _ArtifactStore[
    tuple[_LibraryTables, tuple[LoadedModule, ...]], _LibraryTablesKey
] = _ArtifactStore(capacity=64, persist=False)


def _library_tables_key(graph: ModuleGraph) -> _LibraryTablesKey:
    identities = tuple(
        0 if mid == graph.entry_id else id(loaded) for mid, loaded in graph.modules.items()
    )
    return graph.entry_id, identities, frozenset(graph.wildcard_targets.items())


def retained_library_tables(graph: ModuleGraph) -> _LibraryTables | None:
    """Return the tables of *graph*'s modules other than its entry, if retained."""
    found = _LIBRARY_TABLES.get(_library_tables_key(graph), _EMPTY_SOURCES)
    return None if found is None else found[0]


def retain_library_tables(graph: ModuleGraph, tables: _LibraryTables) -> None:
    """Keep the tables of *graph*'s modules other than its entry, in memory only."""
    libraries = tuple(loaded for mid, loaded in graph.modules.items() if mid != graph.entry_id)
    _LIBRARY_TABLES.put(_library_tables_key(graph), _EMPTY_SOURCES, (tables, libraries))


def retained_module_exports(retainable: RetainedSources) -> dict[ModuleId, _ModuleExports]:
    """Reuse settled export surfaces against their complete source dependencies."""
    from agnette.agl.scope.program import _ModuleExports

    return _served(_EXPORTS, retainable, _ModuleExports)


def retain_module_exports(
    retainable: RetainedSources, exports: Mapping[ModuleId, _ModuleExports]
) -> None:
    """Keep settled export surfaces, including withholding, in memory only."""
    _retain(_EXPORTS, retainable, exports)


def retained_resolved_modules(retainable: RetainedSources) -> dict[ModuleId, ResolvedModule]:
    from agnette.agl.scope.program import ResolvedModule

    return _served(_RESOLVED, retainable, ResolvedModule)


def retain_resolved_modules(
    retainable: RetainedSources, modules: Mapping[ModuleId, ResolvedModule]
) -> None:
    _retain(_RESOLVED, retainable, modules)


def retained_checked_modules(
    retainable: RetainedSources,
) -> dict[ModuleId, CheckedModule | CheckedModuleImage]:
    """Return the checked modules retained for these sources.

    A module is a full ``CheckedModule`` iff some compilation in this process
    checked it, or rehydrated and retained it; it is a data-only
    ``CheckedModuleImage`` while it has only ever come off disk in this
    process (every ``entry_seed_env``/REPL compilation skips retention, so an
    image can outlive many compilations). ``check_program`` rehydrates an
    image onto the environment its own preparation phases build.
    """
    from agnette.agl.typecheck.env import CheckedModule, CheckedModuleImage

    # Disk holds only images; a full object in `served` came from memory.
    served = _served(_CHECKED, retainable, CheckedModuleImage, _resolved_anchors(retainable))
    for mid, module in served.items():
        # An image has no `resolved` to refresh: it is not yet a CheckedModule,
        # and rehydration always attaches the current compilation's resolved
        # module directly (see CheckedModuleImage.rehydrate).
        if not isinstance(module, CheckedModule):
            continue
        resolved = _RESOLVED.get(mid, retainable[mid])
        if resolved is not None and module.resolved is not resolved.resolved:
            served[mid] = replace(module, resolved=resolved.resolved)
            _CHECKED.put(mid, retainable[mid], served[mid])
    return served


def retain_checked_modules(
    retainable: RetainedSources,
    modules: Mapping[ModuleId, CheckedModule],
) -> None:
    """Retain a compilation's checked modules for the next one.

    Memory keeps the full objects; disk keeps only their data-only images, so
    a restored artifact costs a replay of the module's own facts rather than a
    copy of the whole-program type environment.
    """
    # `.image()` persists `own_facts()`. Every member of `modules` has them:
    # it is freshly checked (Phase 4 opens a journal before its body check),
    # rehydrated (`rehydrate` replays into a fresh journal), or an in-process
    # journaled object carried over from an earlier compilation.
    _retain(
        _CHECKED,
        retainable,
        modules,
        disk_form=lambda mid: modules[mid].image(),
        anchored=_resolved_anchors(retainable),
    )


def _resolved_anchors(retainable: RetainedSources) -> _Anchored:
    """Anchor a group's checked images to the resolved modules they could name.

    `retain_resolved_modules` populates `_RESOLVED` for every retainable module
    before any checked artifact is saved or loaded.
    """

    def anchored(group: tuple[ModuleId, ...]) -> list[object]:
        return [
            resolved.resolved
            for module in retainable[group[0]]
            if (sources := retainable.get(module.module_id)) is not None
            and (resolved := _RESOLVED.get(module.module_id, sources)) is not None
        ]

    return anchored


def retained_module_headers(
    retainable: RetainedSources,
) -> dict[ModuleId, EnvironmentFacts]:
    """Return the prepared module headers retained for these sources.

    A module's headers use the same source inputs as its checked artifact.
    Replaying them onto the current environment avoids resolving the same
    type expressions again.
    """
    from agnette.agl.typecheck.env import EnvironmentFacts

    return _served(_HEADERS, retainable, EnvironmentFacts)


def retain_module_headers(
    retainable: RetainedSources,
    headers: Mapping[ModuleId, EnvironmentFacts],
) -> None:
    _retain(_HEADERS, retainable, headers)


def retained_match_sites(
    retainable: RetainedSources,
    owners: Mapping[ModuleId, CheckedModule],
) -> dict[ModuleId, CachedModuleSites]:
    """Return the match sites retained for these sources, paired with *owners*.

    Only compilations whose built-in names follow their sources retain sites or
    ask for them, so sites are a function of the sources and serve whichever
    checked module the current compilation holds for them.
    """
    from agnette.agl.matchcompile import CachedModuleSites, ModuleSitesImage

    served = _served(
        _SITES,
        retainable,
        ModuleSitesImage,
        lambda group: [owners[mid].type_env.type_table for mid in group],
    )
    return {mid: CachedModuleSites(owners[mid], image.sites) for mid, image in served.items()}


def retain_match_sites(
    retainable: RetainedSources,
    sites: Mapping[ModuleId, CachedModuleSites],
) -> None:
    """Retain a compilation's match sites, without the checked modules owning them."""
    from agnette.agl.matchcompile import ModuleSitesImage

    def type_table(mid: ModuleId) -> object:
        # The table the sites name, which a carried-over compilation need not share
        # with its owner.
        return next(
            (site.normalized.type_table for site in sites[mid].sites.values()),
            sites[mid].owner.type_env.type_table,
        )

    _retain(
        _SITES,
        retainable,
        {mid: ModuleSitesImage(cached.sites) for mid, cached in sites.items()},
        anchored=lambda group: [type_table(mid) for mid in group],
    )


def _served[V](
    store: _ArtifactStore[V, ModuleId],
    retainable: RetainedSources,
    expected: type[V],
    anchored: _Anchored | None = None,
) -> dict[ModuleId, V]:
    """Collect every artifact these modules still qualify for.

    *expected* is the store's disk form, which a payload must be an instance
    of to be admitted -- the decoding half of the contract whose encoding half
    is :func:`_retain`'s ``disk_form``.

    Admission checks shape (``isinstance``) and provenance (``_disk_key``'s
    content digest, mixed with ``_compiler_digest()``'s code fingerprint at
    ``artifact_entry``), never the fields inside an admitted object: the
    cache directory is the user's own disposable store, not untrusted input.
    """
    if store.persist:
        for group in _groups(retainable):
            sources = retainable[group[0]]
            if all(store.get(mid, retainable[mid]) is not None for mid in group):
                continue
            payload = artifact_serialization.load(
                _disk_key(sources),
                store.kind,
                _anchors(group, retainable, anchored),
            )
            if isinstance(payload, dict):
                artifacts = cast(dict[object, object], payload)
                for mid in group:
                    artifact = artifacts.get(mid)
                    if isinstance(artifact, expected):
                        store.put(mid, retainable[mid], artifact)
    served: dict[ModuleId, V] = {}
    for module_id, sources in retainable.items():
        artifact = store.get(module_id, sources)
        if artifact is not None:
            served[module_id] = artifact
    return served


def _retain[V](
    store: _ArtifactStore[V, ModuleId],
    retainable: RetainedSources,
    artifacts: Mapping[ModuleId, V],
    *,
    disk_form: Callable[[ModuleId], object] | None = None,
    anchored: _Anchored | None = None,
) -> None:
    """Retain every artifact belonging to one of these modules.

    Memory always keeps *artifacts* themselves; *disk_form*, keyed by module
    id rather than by value, lets a caller persist a smaller, data-only
    stand-in instead (checked modules persist their ``CheckedModuleImage``,
    see :func:`retain_checked_modules`). It belongs on the call, not on the
    store: a store-level disk type erases the concrete *expected* type
    :func:`_served`'s ``isinstance`` narrowing depends on, and a callable
    keyed by module id keeps each caller's mapping visible to the coverage
    gate.
    """
    for group in _groups(retainable):
        sources = retainable[group[0]]
        members = {mid: artifacts[mid] for mid in group if mid in artifacts}
        found = {mid: store.get(mid, sources) for mid in members}
        if all(found[mid] is artifact for mid, artifact in members.items()):
            continue  # already retained; the lookups refreshed them
        changed = any(artifact is None for artifact in found.values())
        for mid, artifact in members.items():
            store.put(mid, sources, artifact)
        if changed and store.persist:
            artifact_serialization.save(
                _disk_key(sources),
                store.kind,
                {mid: (members[mid] if disk_form is None else disk_form(mid)) for mid in members},
                _anchors(group, retainable, anchored),
            )


def _anchors(
    group: tuple[ModuleId, ...], retainable: RetainedSources, anchored: _Anchored | None
) -> tuple[object, ...]:
    """Return a group's positional anchor table, indexed by persistent id.

    It holds the source programs, then what the stage's *anchored* adds. The
    layout cannot differ between a save and a later load of the same entry:
    entry-ness moves a module's node ids between the reserved band and ordinary
    allocation (`modules/parsed_module_cache.py`), so any change to group
    membership breaks `_disk_key` first. Were a shorter tuple ever to reach a
    load regardless, an out-of-range persistent id makes
    `_Reader.persistent_load` raise and the load reports a miss.
    """
    programs = tuple(module.program for module in retainable[group[0]])
    return programs if anchored is None else (*programs, *anchored(group))


def _groups(retainable: RetainedSources) -> tuple[tuple[ModuleId, ...], ...]:
    if isinstance(retainable, _SourceGroups):
        return retainable.groups
    groups: dict[tuple[ModuleId, ...], list[ModuleId]] = {}
    by_sources: dict[Sources, list[ModuleId]] = {}
    for mid, sources in retainable.items():
        group = by_sources.get(sources)
        if group is None:
            group = groups.setdefault(tuple(m.module_id for m in sources), [])
            by_sources[sources] = group
        group.append(mid)
    return tuple(tuple(group) for group in groups.values())


_FINGERPRINTS: _ArtifactStore[bytes, ModuleId] = _ArtifactStore()


def _disk_key(sources: Sources, discriminator: tuple[object, ...] = ()) -> bytes:
    digest = hashlib.sha256(repr(discriminator).encode())
    if sources.expansions:
        digest.update(repr(sources.expansions).encode())
    for module in sources:
        key = module.module_id
        identity = Sources((module,))
        fingerprint = _FINGERPRINTS.get(key, identity)
        if fingerprint is None:
            fingerprint = hashlib.sha256(repr(module).encode()).digest()
            _FINGERPRINTS.put(key, identity, fingerprint)
        digest.update(fingerprint)
    return digest.digest()


def module_fingerprints(retainable: RetainedSources) -> dict[ModuleId, bytes]:
    """Dependency identities used to validate independently lowered modules."""
    return {mid: _disk_key(sources, (mid,)) for mid, sources in retainable.items()}


def module_dependencies(retainable: RetainedSources) -> dict[ModuleId, tuple[ModuleId, ...]]:
    """The modules whose sources each module's fingerprint covers."""
    by_sources: dict[int, tuple[ModuleId, ...]] = {}
    return {
        mid: by_sources.setdefault(id(sources), tuple(module.module_id for module in sources))
        for mid, sources in retainable.items()
    }


def clear_retained_artifacts() -> None:
    """Discard every retained artifact.

    Hosts that replace modules in place, and tests that must observe
    a cold compilation, call this; ordinary compilation never needs it, since a
    replaced file is reparsed and its artifacts then fail their own identity
    condition.
    """
    _DECLARATIONS.clear()
    _EXPORTS.clear()
    _RESOLVED.clear()
    _CHECKED.clear()
    _HEADERS.clear()
    _SITES.clear()
    _FINGERPRINTS.clear()
    _LOWERED.clear()
    _VALIDATED_IR.clear()
    _PREPARED_LIBRARIES.clear()
    _LIBRARY_SOURCES.clear()
    _LIBRARY_TABLES.clear()
