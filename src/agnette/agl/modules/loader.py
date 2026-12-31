"""AgL module-graph loader.

:func:`parse_entry_module` parses an entry source (inline ``-c`` or a file on
disk), and :func:`build_repl_graph` drives the rest of the load-and-graph phase
of the AgL module system from the parsed entry:

1. Inject the standard-library prelude import into the entry.
2. Extract import and export declarations from the module and its named scope regions.
3. BFS over transitive import and export declarations, resolving each module id
   to its canonical file via :func:`~agnette.agl.modules.resolver.resolve_module` (or
   :func:`~agnette.agl.modules.resolver.expand_wildcard` for ``/*`` imports),
   and parsing each file through the process-global cache in
   :mod:`agnette.agl.modules.parsed_module_cache`, whose id namespaces keep
   **node ids disjoint across all modules in the graph**.
4. Terminate traversal when a module id is already loaded — this makes cycles
   finite and safe.
5. Reject any import that resolves to the entry file under an id other than
   the entry's own.
6. Compute the graph's strongly connected components (SCCs), in the order in which
   the whole-program passes process them.

The result is a :class:`ModuleGraph` keyed by one
:class:`~agnette.agl.modules.ids.ModuleId` per module. The entry is keyed by the
module id its owning package declares for its file, and by
:data:`~agnette.agl.modules.ids.ENTRY_ID` when the source has no module identity
(inline ``-c`` source, a REPL splice, or a file no package owns).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import agnette.agl.syntax as syntax
from agnette.agl.diagnostics import AglSyntaxError
from agnette.agl.lexer import spaced_qualifier_collector
from agnette.agl.modules import disk_cache
from agnette.agl.modules.errors import (
    AmbiguousModule,
    ImportEntryError,
    ImportOfTestModuleError,
    MissingExternCompanion,
    ModuleNotFound,
    ModuleReadError,
    PackageImportVisibilityError,
)
from agnette.agl.modules.ids import (
    ENTRY_ID,
    STD_PRELUDE_ID,
    ModuleId,
)
from agnette.agl.modules.parsed_module_cache import (
    cached_parsed_module,
    emits_lexical_advisories,
)
from agnette.agl.modules.resolver import expand_wildcard, resolve_module
from agnette.agl.modules.roots import RootSet
from agnette.agl.syntax.advisories import SpacedQualifier
from agnette.agl.syntax.nodes import (
    ExportDecl,
    FuncDef,
    ImportDecl,
    static_items,
)
from agnette.agl.syntax.spans import SourceId, SourceSpan
from agnette.core import fs
from agnette.util.graph import reachable_nodes
from agnette.util.graph import sccs as _compute_sccs

if TYPE_CHECKING:
    from agnette.agl.artifact_cache import RetainedSources


@dataclass(frozen=True, slots=True)
class LoadedModule:
    """A parsed AgL module and its metadata.

    Attributes
    ----------
    module_id:
        The logical identifier of this module.  The entry program carries the
        module id its package declares for its file, or
        :data:`~agnette.agl.modules.ids.ENTRY_ID` when it has no module identity.
    program:
        The ``Program`` AST produced by parsing this module's source text.
    path:
        Canonical absolute file path.  ``None`` for an inline/``-c`` entry.
    imports:
        :class:`~agnette.agl.syntax.nodes.ImportDecl` nodes extracted from the
        module root and named scope regions.
    export_decls:
        :class:`~agnette.agl.syntax.nodes.ExportDecl` nodes extracted from the
        module root and named scope regions.
    spaced_qualifiers:
        Lexical advisories for qualifier runs this module's source separated
        from their ``::`` by whitespace — see
        :class:`~agnette.agl.syntax.advisories.SpacedQualifier`.
    companion_path:
        The canonical Python companion file path (this module's path with its
        suffix replaced by ``.py``) when ``program`` declares at least one
        ``extern def``; ``None`` otherwise. Always ``None`` for an
        inline/REPL module (``path is None``) since such a module can never
        declare an extern (the scope pass rejects it for lack of a backing
        file).  Verified to exist at load time — see
        :class:`~agnette.agl.modules.errors.MissingExternCompanion`.
    """

    module_id: ModuleId
    program: syntax.Program
    path: Path | None
    imports: tuple[ImportDecl, ...]
    export_decls: tuple[ExportDecl, ...]
    source_text: str
    spaced_qualifiers: tuple[SpacedQualifier, ...]
    companion_path: Path | None

    @property
    def imports_prelude(self) -> bool:
        """Whether an import here, written or implicit, names or matches the prelude."""
        return _import_prelude(self.imports)


class EntryParseSyntaxError(AglSyntaxError):
    """An entry parse failure retaining lexical advisories emitted before it."""

    def __init__(
        self, error: AglSyntaxError, spaced_qualifiers: tuple[SpacedQualifier, ...]
    ) -> None:
        super().__init__(str(error), span=error.span)
        self.spaced_qualifiers = spaced_qualifiers


@dataclass(frozen=True, slots=True)
class ParsedEntryModule:
    """The parsed entry and metadata shared by entry-loading paths."""

    program: syntax.Program
    next_id: int
    spaced_qualifiers: tuple[SpacedQualifier, ...]


@dataclass(frozen=True, slots=True)
class ModuleGraph:
    """The fully-loaded module graph for an AgL program.

    Attributes
    ----------
    modules:
        ``{ModuleId: LoadedModule}`` for every reachable module (entry +
        library imports), the entry keyed by :attr:`entry_id`.
    entry_id:
        The entry module's identity: the module id its owning package declares
        for its file, or :data:`~agnette.agl.modules.ids.ENTRY_ID` when the entry
        source has no module identity. Ask for the entry by this id rather
        than by the sentinel.
    sccs:
        Strongly-connected components of the dependency graph, computed by
        Tarjan's algorithm. Each SCC is a tuple of :class:`ModuleId` values;
        the outer tuple is in **reverse topological order**.
    adjacency:
        Direct dependency edges for every loaded module. This includes imports
        and exports after wildcard expansion; uses do not create edges. It is
        the authoritative reachability relation for graph consumers.
    source_adjacency:
        The subset of direct dependency edges authored in source. Loader
        injections are absent, retaining provenance for runtime inventories.
    wildcard_targets:
        The modules each wildcard prefix among the graph's imports and exports
        expanded to. A loaded module under a prefix need not be one of them.
    """

    modules: dict[ModuleId, LoadedModule]
    entry_id: ModuleId
    sccs: tuple[tuple[ModuleId, ...], ...]
    adjacency: dict[ModuleId, tuple[ModuleId, ...]]
    source_adjacency: dict[ModuleId, tuple[ModuleId, ...]] = field(default_factory=dict)
    roots: RootSet = field(default_factory=lambda: RootSet(roots=frozenset()))
    wildcard_targets: dict[tuple[str, ...], tuple[ModuleId, ...]] = field(default_factory=dict)
    # Memo for dependency_closures. The graph is frozen, so a closure computed
    # once holds for its lifetime; it takes no part in equality or repr, and
    # being init-less it is never carried over by `replace`, which is free to
    # hand back a graph with different modules or edges.
    _closures: dict[ModuleId, tuple[LoadedModule, ...]] = field(
        default_factory=dict, compare=False, repr=False, init=False
    )
    # Memo for source_reachable_modules, held under the same terms as
    # _closures. Filled one queried module at a time: a source closure is
    # ordered by the walk that produced it, and such an order cannot be
    # assembled from the closures of a module's neighbours, so entries a
    # caller never asks for are never walked.
    _source_closures: dict[ModuleId, tuple[ModuleId, ...]] = field(
        default_factory=dict, compare=False, repr=False, init=False
    )

    # Artifact source groups share this graph's lifetime and replacement rules.
    _retained_sources: RetainedSources | None = field(
        default=None, compare=False, repr=False, init=False
    )

    def dependency_closures(self) -> Mapping[ModuleId, tuple[LoadedModule, ...]]:
        """Return each loaded module's transitive dependencies, itself included.

        Closures hold the loaded modules themselves, ordered by module id so
        two graphs list the same modules alike. Computed for the whole graph at
        once on first use: :attr:`sccs` lists components dependencies-first, so
        a component's outside neighbours already have their closures when it is
        reached. Members of an SCC share one sorted, materialized tuple.
        """
        if not self._closures:
            reached: dict[ModuleId, frozenset[ModuleId]] = {
                module_id: frozenset((module_id,)) for module_id in self.modules
            }
            for component in self.sccs:
                members = frozenset(component)
                closure = members.union(
                    *(
                        reached[neighbour]
                        for member in component
                        for neighbour in self.adjacency.get(member, ())
                        if neighbour not in members
                    )
                )
                for member in component:
                    reached[member] = closure
            materialized: dict[frozenset[ModuleId], tuple[LoadedModule, ...]] = {}
            for module_id in self.modules:
                reached_ids = reached[module_id]
                loaded = materialized.get(reached_ids)
                if loaded is None:
                    loaded = tuple(
                        self.modules[reached_id]
                        for reached_id in sorted(
                            reached_ids & self.modules.keys(), key=_mid_sort_key
                        )
                    )
                    materialized[reached_ids] = loaded
                self._closures[module_id] = loaded
        return self._closures

    def source_reachable_modules(self, module_id: ModuleId) -> tuple[ModuleId, ...]:
        """Return modules reachable through source-authored import/export edges.

        ``source_adjacency`` records edge provenance at load time, excluding
        loader-injected standard-library edges. The walk is memoized per
        module: the graph is frozen, so one module's closure is the same on
        every later ask, however many programs it declares.
        """
        closure = self._source_closures.get(module_id)
        if closure is not None:
            return closure
        adjacency = self.source_adjacency or self.adjacency
        closure = reachable_nodes(module_id, adjacency.__getitem__)
        self._source_closures[module_id] = closure
        return closure

    def import_target(self, module_id: ModuleId, *, importer: Path | None) -> Path | None:
        """The file an ``import`` of *module_id* in *importer* would load, or ``None`` if it fails.

        *importer* is the importing module's canonical file, ``None`` for a source without one.
        The import fails when no single file is *module_id* (a module of this graph, or one its
        roots resolve uniquely), when that file is the entry program, or when package
        visibility forbids the edge.
        """
        if module_id in self.modules:
            path = self.modules[module_id].path
        else:
            try:
                path = resolve_module(module_id, self.roots)
            except (AmbiguousModule, ModuleNotFound):
                return None
        if path is None or path == self.modules[self.entry_id].path:
            return None
        try:
            _check_package_import_visibility(importer, path, module_id, roots=self.roots, span=None)
        except (ImportOfTestModuleError, PackageImportVisibilityError):
            return None
        return path

    def owner_of(self, module_id: ModuleId) -> Path | None:
        """Return the owner of a loaded module (:meth:`RootSet.owner_of`)."""
        return self.roots.owner_of(module_id, self.modules[module_id].path)

    def resource_root_for(self, module_id: ModuleId) -> Path | None:
        """Return the filesystem anchor used by a module's resource calls."""
        path = self.modules[module_id].path
        if path is None:
            return None
        package = self.roots.owning_package(path)
        if package is not None:
            return package.root
        return next(
            (root for root in self.roots.stdlib_roots if path.resolve().is_relative_to(root)),
            path.parent,
        )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _extract_imports(program: syntax.Program) -> tuple[ImportDecl, ...]:
    """Return a module's imports, including region-nested declarations.

    Named scope regions are transparent to this walk. Imports create
    module-graph edges; ``use`` declarations do not, and the scope pass reads
    them straight from the AST. Declarations inside ordinary nested blocks are
    not valid and are ignored here (the scope pass enforces the restriction).
    """
    return tuple(item for item in static_items(program.body.items) if isinstance(item, ImportDecl))


def _extract_exports(program: syntax.Program) -> tuple[ExportDecl, ...]:
    """Return the module's ExportDecl nodes, including region-nested ones.

    Named scope regions are transparent to this walk, so a scoped ``export``
    is discovered exactly like a root one. Exports inside an ordinary nested
    block are not valid and are ignored here (the scope pass enforces the
    restriction).
    """
    return tuple(item for item in static_items(program.body.items) if isinstance(item, ExportDecl))


def _companion_path_for(
    module_id: ModuleId, program: syntax.Program, path: Path | None
) -> Path | None:
    """Derive and verify *module_id*'s Python companion path, if it needs one.

    A module needs a companion iff it declares at least one ``extern def``.
    Scoped externs select their unqualified member names from that same
    companion. Returns ``None`` for modules with no extern declarations and
    for inline/REPL modules (``path is None``) — the scope pass rejects
    ``extern def`` in a module with no backing file, so such a module never
    needs a companion.

    :raises MissingExternCompanion: when the module declares an extern but the
        derived ``.py`` sibling file does not exist.
    """
    if path is None:
        return None
    externs: list[FuncDef] = []

    def collect_extern(node: object) -> None:
        if isinstance(node, FuncDef) and node.is_extern:
            externs.append(node)

    syntax.walk(program, collect_extern)
    if not externs:
        return None
    companion_path = path.with_suffix(".py")
    if not fs.is_file(companion_path):
        raise MissingExternCompanion(module_id, companion_path, span=externs[0].span)
    return companion_path


_IMPLICIT_IMPORT_SOURCE = SourceId(label="<stdlib-import>")
"""Source of the implicit prelude import, which has no text to point at."""


def _import_error_span(decl: _ModuleDependencyDecl) -> SourceSpan | None:
    """Return where an error about *decl* is reported: none for the implicit prelude import."""
    return None if decl.span.source == _IMPLICIT_IMPORT_SOURCE else decl.span


def _synthetic_stdlib_import(node_id: int) -> ImportDecl:
    span = SourceSpan(
        start_line=0,
        start_col=0,
        end_line=0,
        end_col=0,
        start_offset=0,
        end_offset=0,
        source=_IMPLICIT_IMPORT_SOURCE,
    )
    return ImportDecl(
        module_path=STD_PRELUDE_ID.segments,
        wildcard=False,
        alias=None,
        tail=(),
        hidden=(),
        span=span,
        node_id=node_id,
    )


def _import_prelude(imports: Iterable[ImportDecl]) -> bool:
    """Whether one of *imports* names the prelude, or is a wildcard matching it."""
    return any(
        decl.module_path == STD_PRELUDE_ID.segments
        or (decl.wildcard and STD_PRELUDE_ID.segments[: len(decl.module_path)] == decl.module_path)
        for decl in imports
    )


def _with_default_stdlib_import(
    program: syntax.Program,
    *,
    import_node_id: int,
) -> syntax.Program:
    if _import_prelude(_extract_imports(program)):
        return program
    std_import = _synthetic_stdlib_import(import_node_id)
    body = syntax.Block(
        items=(std_import, *program.body.items),
        span=program.body.span,
        node_id=program.body.node_id,
    )
    return replace(program, body=body)


# ---------------------------------------------------------------------------
# Tarjan's SCC algorithm
# ---------------------------------------------------------------------------


def _mid_sort_key(mid: ModuleId) -> tuple[str, ...]:
    return mid.segments


_ModuleDependencyDecl = ImportDecl | ExportDecl


_ResolvedDependency = tuple[ModuleId, _ModuleDependencyDecl, Path]


def _pair_sort_key(pair: _ResolvedDependency) -> tuple[str, ...]:
    return pair[0].segments


def _check_package_import_visibility(
    source_path: Path | None,
    target_path: Path,
    target_id: ModuleId,
    *,
    roots: RootSet,
    span: SourceSpan | None,
) -> None:
    """Reject edges into hidden test modules and undeclared package-to-package edges.

    A package module may import a test module only if it is itself a test module
    of the same package. Canonical paths establish ownership, keeping ad-hoc
    entry and loose-root modules open even when they import mounted packages. A
    dependency key is not enough: the resolved target must actually be owned by
    its mounted package, so a loose module cannot borrow package visibility by
    sharing a declared dependency's leading path segment.
    """
    if source_path is None:
        return
    source = roots.owned_tree(source_path)
    if source is None:
        return
    source_tree, source_package = source
    target_tree, target_package = roots.owned_tree(target_path) or (None, None)
    if target_tree is not None and target_package is not None and target_tree.tests:
        if not (source_tree.tests and source_package == target_package):
            raise ImportOfTestModuleError(target_package.manifest.name, target_id, span=span)
    if roots.is_standard_library_path(target_path):
        return
    importer = source_package.manifest.name
    if target_package is None:
        raise PackageImportVisibilityError(
            importer,
            target_id.segments[0],
            f"cannot import module '{target_id.display()}', which belongs to no package",
            span=span,
        )
    target = target_package.manifest.name
    if target_id.segments[0] != target:
        mounted = ModuleId(segments=target_package.module_id_segments(target_path))
        raise PackageImportVisibilityError(
            importer,
            target,
            f"must import module '{target_id.display()}' as '{mounted.display()}'",
            span=span,
        )
    if target_package == source_package or target in (
        source_package.manifest.required_dependencies(source_tree.tests)
    ):
        return
    tables = "[dependencies] or [test.dependencies]" if source_tree.tests else "[dependencies]"
    raise PackageImportVisibilityError(
        importer,
        target,
        f"imports package '{target}' without depending on it; "
        f"list '{target}' in {tables} of its manifest",
        span=span,
    )


def _tarjan_sccs(
    graph: dict[ModuleId, list[ModuleId]],
) -> tuple[tuple[ModuleId, ...], ...]:
    """Compute SCCs of *graph* using Tarjan's algorithm.

    Parameters
    ----------
    graph:
        Adjacency list mapping each :class:`ModuleId` to its direct
        dependencies (import targets that are in the loaded set).

    Returns
    -------
    tuple[tuple[ModuleId, ...], ...]
        SCCs in **reverse topological order** (sinks first, roots last).
    """
    return _compute_sccs(graph, key=_mid_sort_key)


def load_parsed_module(module_id: ModuleId, path: Path) -> LoadedModule:
    """Serve one module's parse from the shared cache, parsing only on a miss.

    The single entry point for a caller that needs a module's AST without
    building a graph around it — package command discovery is one. It keys the
    same cache the graph loader keys, so a module parsed here is reused there
    and the reverse, and neither parses source the other already has.
    """
    build = partial(_parse_imported_module, module_id, path, default_stdlib=True)
    return cached_parsed_module(module_id, path, default_stdlib=True, build=build)


def refresh_loaded_module(module: LoadedModule, start_id: int) -> tuple[LoadedModule, int]:
    """Give a parsed module fresh identities without reloading its source."""
    from agnette.agl.syntax.rewrite import refresh_node_ids

    program, next_id = refresh_node_ids(module.program, start_id)
    return replace(
        module,
        program=program,
        imports=_extract_imports(program),
        export_decls=_extract_exports(program),
    ), next_id


def _parse_imported_module(
    module_id: ModuleId,
    path: Path,
    start_id: int,
    source_text: str,
    *,
    default_stdlib: bool,
) -> tuple[LoadedModule, int]:
    """Parse one imported module, seeding its node ids from *start_id*.

    Returns the module together with the first node id it did not consume.
    This is the whole per-module load step, so the parsed-module cache can own
    an identical module without the loader duplicating it; the cache reads the
    file and passes the text in, so the source is read exactly once.
    """
    from agnette.agl.parser.parser import parse_program_seeded

    file_source_id = SourceId(label=str(path))
    with spaced_qualifier_collector() as spaced_sink:
        program, next_id = parse_program_seeded(
            source_text,
            start_id=start_id,
            source=file_source_id,
        )
    if default_stdlib and module_id != STD_PRELUDE_ID:
        program = _with_default_stdlib_import(program, import_node_id=next_id)
        next_id += 1
    loaded = LoadedModule(
        module_id=module_id,
        program=program,
        path=path,
        imports=_extract_imports(program),
        export_decls=_extract_exports(program),
        source_text=source_text,
        spaced_qualifiers=tuple(spaced_sink),
        companion_path=_companion_path_for(module_id, program, path),
    )
    return loaded, next_id


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _load_into_graph(
    entry_loaded: LoadedModule,
    *,
    entry_id: ModuleId,
    roots: RootSet,
    canonical_entry_path: Path | None,
    seed_modules: dict[ModuleId, LoadedModule],
    start_id: int,
    default_stdlib: bool,
) -> tuple[ModuleGraph, int, dict[ModuleId, LoadedModule]]:
    """BFS the transitive module graph from *entry_loaded*.

    Core of :func:`build_repl_graph`.  *seed_modules*
    are already-loaded library modules reused without re-parsing (empty for a
    fresh whole-program load; the REPL cache otherwise).  Newly-discovered
    modules take their node ids from the parsed-module cache's namespaces, so ids stay
    disjoint across the graph and *start_id* is returned unchanged.

    The import-graph adjacency list is captured during traversal: every wildcard
    is expanded exactly once (feeding both the BFS queue and the adjacency list),
    so no module is re-resolved when SCCs are computed.

    Returns the assembled :class:`ModuleGraph`, the next free node id, and the
    dict of modules loaded during this call (those not in *seed_modules*).  A named
    entry is among them: it was loaded now, under a module id anything else in
    the graph may name, so a caller asking what this call made available must
    see it exactly as it would had an import reached the same file.  An
    anonymous entry is not, since no id names it.
    """
    modules: dict[ModuleId, LoadedModule] = dict(seed_modules)
    modules[entry_id] = entry_loaded
    newly_loaded: dict[ModuleId, LoadedModule] = {}
    if not entry_id.is_entry:
        newly_loaded[entry_id] = entry_loaded
    adj: dict[ModuleId, list[ModuleId]] = {}
    source_adj: dict[ModuleId, list[ModuleId]] = {}
    next_id = start_id

    # BFS queue: (module id, dependency decl, canonical target path). We sort each
    # batch of newly-discovered ids before enqueuing so the traversal order is
    # stable regardless of dict/set ordering.
    queue: deque[_ResolvedDependency] = deque()
    # Successful lookups are stable within this load, never across graph builds.
    dependency_paths: dict[tuple[tuple[str, ...], bool], dict[ModuleId, Path]] = {}

    def _resolve_dependencies(
        source: ModuleId,
        decls: tuple[_ModuleDependencyDecl, ...],
    ) -> None:
        """Record *source*'s module dependencies in ``adj`` and enqueue new ones."""
        targets: list[ModuleId] = []
        source_targets: list[ModuleId] = []
        new_pairs: list[_ResolvedDependency] = []
        source_path = modules[source].path
        for decl in decls:
            span = _import_error_span(decl)
            key = (tuple(decl.module_path), decl.wildcard)
            targets_by_id = dependency_paths.get(key)
            if targets_by_id is None:
                if decl.wildcard:
                    targets_by_id = expand_wildcard(key[0], roots, span=span)
                else:
                    target_id = ModuleId(segments=key[0])
                    try:
                        targets_by_id = {target_id: resolve_module(target_id, roots, span=span)}
                    except ModuleNotFound as error:
                        raise error.advised()
                dependency_paths[key] = targets_by_id
            for mid, target_path in targets_by_id.items():
                _check_package_import_visibility(
                    source_path, target_path, mid, roots=roots, span=span
                )
                targets.append(mid)
                if decl.span.source != _IMPLICIT_IMPORT_SOURCE:
                    source_targets.append(mid)
                if mid not in modules:
                    new_pairs.append((mid, decl, target_path))
        adj[source] = targets
        source_adj[source] = source_targets
        new_pairs.sort(key=_pair_sort_key)
        queue.extend(new_pairs)

    _resolve_dependencies(entry_id, (*entry_loaded.imports, *entry_loaded.export_decls))

    # Cached modules were loaded in an earlier REPL compilation. Rebuild their
    # adjacency before draining the queue so any dependency absent from this
    # invocation's cache is loaded normally.
    for mid, loaded in modules.items():
        if mid != entry_id:
            _resolve_dependencies(mid, (*loaded.imports, *loaded.export_decls))

    while queue:
        mid, decl, canon_path = queue.popleft()

        # Already loaded (cycle, shared dep, or cached) — terminate this branch.
        if mid in modules:
            continue

        # Reject any import that resolves to the entry file.
        if canonical_entry_path is not None and canon_path == canonical_entry_path:
            raise ImportEntryError(mid, canonical_entry_path, span=_import_error_span(decl))

        build = partial(_parse_imported_module, mid, canon_path, default_stdlib=default_stdlib)
        try:
            loaded = cached_parsed_module(
                mid, canon_path, default_stdlib=default_stdlib, build=build
            )
        except ModuleReadError as error:
            error.span = _import_error_span(decl)
            raise
        modules[mid] = loaded
        newly_loaded[mid] = loaded
        _resolve_dependencies(mid, (*loaded.imports, *loaded.export_decls))

    sccs = _tarjan_sccs(adj)
    graph = ModuleGraph(
        modules=modules,
        entry_id=entry_id,
        sccs=sccs,
        adjacency={mid: tuple(targets) for mid, targets in adj.items()},
        source_adjacency={mid: tuple(targets) for mid, targets in source_adj.items()},
        roots=roots,
        wildcard_targets={
            prefix: tuple(targets)
            for (prefix, wildcard), targets in dependency_paths.items()
            if wildcard
        },
    )
    return graph, next_id, newly_loaded


def entry_source_id(entry_path: Path | None) -> SourceId:
    """Return the source id of an entry: its canonical path, or ``<code>`` without a file."""
    return SourceId(label=str(entry_path.resolve()) if entry_path is not None else "<code>")


def parse_entry_module(
    entry_source: str,
    *,
    entry_path: Path | None,
    inline_code: bool = False,
) -> ParsedEntryModule:
    """Parse an entry source and collect its lexical advisories.

    *inline_code* applies the ``agm exec -c`` synthetic-entry wrap. Syntax
    failures intentionally propagate to let callers choose their own raising or
    diagnostic-capturing policy. A parse is cached on disk by source text, so a
    known entry loads no parser; one emitting TAB advisories is not cached, as
    for imported modules.
    """
    source_id = entry_source_id(entry_path)
    cacheable = not emits_lexical_advisories(entry_source)
    if cacheable:
        cached = disk_cache.load_entry(source_id.label, inline_code, entry_source)
        if cached is not None:
            return cached
    from agnette.agl.parser.parser import parse_program_seeded
    from agnette.agl.parser.wrap import wrap_inline_program

    with spaced_qualifier_collector() as spaced_sink:
        try:
            program, next_id = parse_program_seeded(entry_source, start_id=0, source=source_id)
        except AglSyntaxError as error:
            raise EntryParseSyntaxError(error, tuple(spaced_sink)) from error
    if inline_code:
        program, next_id = wrap_inline_program(program, next_node_id=next_id)
    parsed = ParsedEntryModule(
        program=program,
        next_id=next_id,
        spaced_qualifiers=tuple(spaced_sink),
    )
    if cacheable:
        disk_cache.save_entry(parsed, source_id.label, inline_code, entry_source)
    return parsed


def _entry_module_id(canonical_entry_path: Path | None, roots: RootSet) -> ModuleId:
    """Return the identity the graph's entry module is keyed by.

    A mounted package declares its module trees, so a file inside one is that
    package's module however it was reached: it keeps its declared id,
    and the rest of the package may import it back.  Every other entry — inline
    ``-c`` source, a REPL splice, a file under a loose root — has no module
    identity and takes :data:`~agnette.agl.modules.ids.ENTRY_ID`.

    An identity is only worth having when it is the one everything else would
    reach the file by, so the derived id is kept only if resolving it against
    the same roots leads back to this very file.  Where it cannot — the id is
    unspellable, resolves nowhere, resolves to several files, or resolves to a
    different one — the file simply has no identity, exactly like a loose one.
    """
    if canonical_entry_path is None:
        return ENTRY_ID
    derived = roots.package_module_id_for(canonical_entry_path)
    if derived is None or not _resolves_back_to(derived, canonical_entry_path, roots):
        return ENTRY_ID
    return derived


def _resolves_back_to(module_id: ModuleId, path: Path, roots: RootSet) -> bool:
    """Return whether *module_id* is spellable and *roots* resolve it to *path*."""
    try:
        ModuleId.from_path(module_id.path_str())
    except ValueError:
        return False
    try:
        return resolve_module(module_id, roots) == path
    except (AmbiguousModule, ModuleNotFound):
        return False


def _build_entry_loaded_module(
    program: syntax.Program,
    next_id: int,
    *,
    entry_id: ModuleId,
    canonical_entry_path: Path | None,
    default_stdlib: bool,
    spaced_qualifiers: tuple[SpacedQualifier, ...],
    source_text: str,
) -> tuple[LoadedModule, int]:
    """Build the entry :class:`LoadedModule` from an already-parsed program.

    Used by :func:`build_repl_graph`. Injects the ``std/prelude`` prelude import when
    *default_stdlib* is set, consuming one more node id, and derives the
    companion path for a declared extern. The prelude never imports itself, so
    an entry that *is* ``std/prelude`` is exempt exactly as the library path
    is. Returns the built module together with the next free node id.
    """
    if default_stdlib and entry_id != STD_PRELUDE_ID:
        program = _with_default_stdlib_import(program, import_node_id=next_id)
        next_id += 1
    imports = _extract_imports(program)
    entry_loaded = LoadedModule(
        module_id=entry_id,
        program=program,
        path=canonical_entry_path,
        imports=imports,
        export_decls=_extract_exports(program),
        source_text=source_text,
        spaced_qualifiers=spaced_qualifiers,
        companion_path=_companion_path_for(entry_id, program, canonical_entry_path),
    )
    return entry_loaded, next_id


def build_repl_graph(
    program: syntax.Program,
    next_start_id: int,
    *,
    path: Path | None,
    cached: dict[ModuleId, LoadedModule],
    roots: RootSet,
    default_stdlib: bool = True,
    spaced_qualifiers: tuple[SpacedQualifier, ...] = (),
    source_text: str,
) -> tuple[ModuleGraph, int, dict[ModuleId, LoadedModule]]:
    """Build a module graph from an already-parsed entry program.

    Accepts an already-parsed ``Program`` AST (from the REPL's per-entry
    parse, or from :func:`parse_entry_module` in a host pipeline) and performs
    BFS loading only for library modules that are not already cached. Node ids
    in newly-loaded modules are seeded from *next_start_id* so they remain
    disjoint from the entry and from any previously loaded modules.

    Parameters
    ----------
    program:
        The already-parsed entry ``Program`` AST.
    next_start_id:
        The next node id to use for newly-loaded library modules.
    path:
        Canonical file path of the entry, or ``None`` for inline/REPL.
    cached:
        Already-loaded library modules from prior REPL entries (by module id).
        These are reused without re-parsing.
    roots:
        The assembled :class:`~agnette.agl.modules.roots.RootSet` to search.
    default_stdlib:
        Whether to inject the standard-library prelude into the entry and
        newly loaded library modules.
    spaced_qualifiers:
        Spaced-qualifier advisories collected while *program* was lexed.
    source_text:
        The normalized text *program* was parsed from, recorded on the entry
        ``LoadedModule``: scope places ``@allow`` regions from it, and deep
        IR-validation span checks and runtime source slicing read it. ``""``
        only for a synthetic entry with no source.

    Returns
    -------
    tuple[ModuleGraph, int, dict[ModuleId, LoadedModule]]
        - The full :class:`ModuleGraph` (entry + all library modules).
        - The updated ``next_start_id`` after loading any new modules.
        - A dict of newly-loaded modules (not in *cached*) for promotion,
          including the entry when a package names it.
    """
    canonical_entry_path = path.resolve() if path is not None else None

    seed_modules = dict(cached)
    entry_id = _entry_module_id(canonical_entry_path, roots)
    entry_loaded, next_start_id = _build_entry_loaded_module(
        program,
        next_start_id,
        entry_id=entry_id,
        canonical_entry_path=canonical_entry_path,
        default_stdlib=default_stdlib,
        spaced_qualifiers=spaced_qualifiers,
        source_text=source_text,
    )

    return _load_into_graph(
        entry_loaded,
        entry_id=entry_id,
        roots=roots,
        canonical_entry_path=canonical_entry_path,
        seed_modules=seed_modules,
        start_id=next_start_id,
        default_stdlib=default_stdlib,
    )
