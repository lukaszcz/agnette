"""Contribution-based import environments and the qualifier routes they name.

Surfaces keep everything an import brings, ``hiding`` included: what a
``hiding`` removes is told by identity (:attr:`ImportEnv.decl_hiding`, the
:class:`ImportWay` a member is reached by) where a reading is decided, never by
filtering a surface.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import InitVar, dataclass, field, replace
from threading import Lock
from types import MappingProxyType
from typing import TypeAlias

from agnette.agl.diagnostics import name_hint, spelled_hint
from agnette.agl.modules.ids import ModuleId, spell_declaration
from agnette.agl.scope.symbols import (
    MissRepair,
    UnknownMemberError,
    reject_unreadable_binding_name,
)
from agnette.agl.scope.symbols import import_item_path as _item_path
from agnette.agl.scope.symbols import to_bare_atom as _atom
from agnette.agl.scope.symbols import to_bare_path as _path
from agnette.agl.syntax.nodes import (
    ImportDecl,
    ImportItem,
)
from agnette.agl.syntax.spans import SourceSpan

__all__ = [
    "ItemDeclaration",
    "ImportEnv",
    "ImportTarget",
    "ImportWay",
    "BareRoute",
    "NameAtom",
    "PathAtom",
    "QName",
    "ScopeOrigins",
    "SingleTarget",
    "WildcardTarget",
    "alias_prefix",
    "build_import_env",
    "validate_import_items",
    "contribution_routes",
    "import_env_depth",
    "matching_atoms",
    "qualifier_candidates",
    "qualifier_exposures",
    "qualifier_member_ways",
    "qualifier_members",
    "qualifier_scope_paths",
    "unqualified_exposures",
]

PathAtom: TypeAlias = tuple[str, ...]
# Root members use strings at this boundary; scoped members use structured
# tuples. All policy operations normalize both forms.
NameAtom: TypeAlias = str | PathAtom
QName: TypeAlias = tuple[ModuleId, NameAtom]
ScopeOrigins: TypeAlias = frozenset[QName]


@dataclass(frozen=True, slots=True)
class ImportWay:
    """One way an import declaration reaches a declaration.

    ``withheld`` holds the declarations the imported module's export ``hiding``
    removes beneath the atom the import brought it by; it belongs to that way
    alone, whatever other atom or module exports the same declaration.
    """

    node_id: int
    withheld: frozenset[QName] = frozenset()


Exposure: TypeAlias = tuple[NameAtom, QName, frozenset[ImportWay]]
"""A path imports expose, what it names, and the ways import declarations reach it."""
BareRoute: TypeAlias = tuple[ModuleId, PathAtom]


def _path_sort_key(atom: NameAtom) -> str:
    return "::".join(_path(atom))


def _origin_sort_key(qname: QName) -> tuple[str, str]:
    return qname[0].path_str(), _path_sort_key(qname[1])


@dataclass(frozen=True, slots=True)
class SingleTarget:
    """The import resolves to exactly one module."""

    module: ModuleId


@dataclass(frozen=True, slots=True)
class WildcardTarget:
    """The wildcard import expands to these modules."""

    modules: frozenset[ModuleId]


ImportTarget = SingleTarget | WildcardTarget


def _frozen_routes(
    routes: Mapping[tuple[str, ...], set[ModuleId]],
) -> Mapping[tuple[str, ...], tuple[ModuleId, ...]]:
    return MappingProxyType(
        {
            qualifier: tuple(sorted(modules, key=ModuleId.path_str))
            for qualifier, modules in routes.items()
        }
    )


@dataclass(frozen=True, slots=True)
class RouteSurface:
    """What one import route -- an alias, or the module path -- brings from a module.

    ``decls`` are the import declarations forming the route, ``member_ways``
    the ways they reach each member by.
    """

    members: Mapping[NameAtom, QName] = field(default_factory=dict)
    scope_paths: frozenset[NameAtom] = frozenset()
    member_ways: Mapping[NameAtom, frozenset[ImportWay]] = field(default_factory=dict)
    decls: frozenset[int] = frozenset()


_NO_SURFACE = RouteSurface()


@dataclass(frozen=True, slots=True)
class ModuleContribution:
    """One imported module's route-keyed declaration and named-scope contribution.

    ``routes`` maps each alias, and ``None`` for the module path, to what it
    brings; ``exports`` is everything the module exports.
    """

    module: ModuleId
    members: Mapping[NameAtom, QName]
    path_enabled: bool
    aliases: frozenset[str]
    routes: Mapping[str | None, RouteSurface] = field(default_factory=dict)
    exports: Mapping[NameAtom, QName] = field(default_factory=dict)
    _geometry: InitVar[_ExportGeometry | None] = None

    def __post_init__(self, _geometry: _ExportGeometry | None) -> None:
        members = _ordered_members(self.members) if _geometry is None else _geometry.members
        object.__setattr__(
            self,
            "exports",
            _ordered_members(self.exports) if _geometry is None else _geometry.exports,
        )
        ordered: list[str | None] = [None] if None in self.routes else []
        ordered.extend(sorted(route for route in self.routes if route is not None))
        routes: Mapping[str | None, RouteSurface] = MappingProxyType(
            {
                route: replace(
                    self.routes[route],
                    members=(
                        members
                        if self.routes[route].members is self.members
                        or self.routes[route].members == self.members
                        else _ordered_members(self.routes[route].members)
                    ),
                    member_ways=MappingProxyType(dict(self.routes[route].member_ways)),
                )
                for route in ordered
            }
        )
        object.__setattr__(self, "members", members)
        object.__setattr__(self, "routes", routes)


def _ordered_members(members: Mapping[NameAtom, QName]) -> Mapping[NameAtom, QName]:
    return MappingProxyType({atom: members[atom] for atom in sorted(members, key=_path_sort_key)})


def _frozen_tables[K, L, V](tables: Mapping[K, Mapping[L, V]]) -> Mapping[K, Mapping[L, V]]:
    return MappingProxyType({key: MappingProxyType(dict(table)) for key, table in tables.items()})


@dataclass(frozen=True, slots=True)
class ItemDeclaration:
    """The declaration one tail or ``hiding`` item names in one imported *module*.

    ``declaration`` is the export the item's path, or its longest prefix
    naming an exported alias, selects; ``beneath`` is the rest of the path,
    read beneath that alias's target by scope. ``item`` and ``span`` spell
    a path naming nothing. ``withheld`` is what the module's export ``hiding``
    removes beneath that alias.
    """

    module: ModuleId
    item: PathAtom
    declaration: QName
    beneath: PathAtom
    span: SourceSpan
    withheld: frozenset[QName] = frozenset()


@dataclass(frozen=True, slots=True)
class ImportEnv:
    """Pure contribution environment, including structured public paths.

    ``decl_bare_ways`` holds, per region-scoped import declaration (keyed by its
    ``node_id``), exactly the atoms *that declaration alone* contributes bare,
    each with its origins and the ways reaching them. It is kept separate from
    ``unqualified`` -- the module-wide bare table a root-position tailed import
    feeds -- so a scoped import's bare names can be snapshotted onto its own
    region instead of leaking to the whole module; its qualifier route still
    flows through ``contributions``. Each atom maps to every origin it draws
    from a wildcard's expansion, exactly like ``unqualified``: two modules
    exposing the same bare name is deferred to the name's first use, not raised
    here. ``decl_scope_routes`` carries, per tailed declaration at the root or
    in a region, the parallel namespace-only contribution for scopes that have
    no declaration member to put in a bare table. ``unqualified_ways`` holds
    the ways import declarations reach each root bare atom's origins by, as
    :attr:`RouteSurface.member_ways` does a route's members.
    ``decl_hiding`` holds the declarations each tailed or routed declaration's
    ``hiding`` names, which scope removes from every spelling it contributes.
    ``decl_tail_beneath`` holds, per tailed declaration, each spelling a tail
    item naming a path beneath an exported alias exposes, with the items;
    scope reads the path beneath the target.
    """

    contributions: Mapping[ModuleId, ModuleContribution]
    unqualified: Mapping[NameAtom, frozenset[QName]]
    decl_bare_ways: Mapping[int, Mapping[NameAtom, Mapping[QName, frozenset[ImportWay]]]] = field(
        default_factory=dict
    )
    unqualified_routes: Mapping[NameAtom, frozenset[BareRoute]] = field(default_factory=dict)
    decl_bare_routes: Mapping[int, Mapping[NameAtom, frozenset[BareRoute]]] = field(
        default_factory=dict
    )
    decl_scope_routes: Mapping[int, Mapping[NameAtom, frozenset[BareRoute]]] = field(
        default_factory=dict
    )
    unqualified_ways: Mapping[NameAtom, Mapping[QName, frozenset[ImportWay]]] = field(
        default_factory=dict
    )
    decl_hiding: Mapping[int, tuple[ItemDeclaration, ...]] = field(default_factory=dict)
    decl_tail_beneath: Mapping[int, Mapping[NameAtom, frozenset[ItemDeclaration]]] = field(
        default_factory=dict
    )
    scope_origins_by_route: Mapping[BareRoute, ScopeOrigins] = field(default_factory=dict)
    suffix_routes: Mapping[tuple[str, ...], tuple[ModuleId, ...]] = field(
        init=False, repr=False, compare=False
    )
    anchored_routes: Mapping[tuple[str, ...], tuple[ModuleId, ...]] = field(
        init=False, repr=False, compare=False
    )

    _geometry_depth: InitVar[int | None] = None
    maximum_depth: int = field(init=False, repr=False, compare=False)

    def __post_init__(self, _geometry_depth: int | None) -> None:
        contributions: Mapping[ModuleId, ModuleContribution] = MappingProxyType(
            {
                module: self.contributions[module]
                for module in sorted(self.contributions, key=ModuleId.path_str)
            }
        )
        unqualified: Mapping[NameAtom, frozenset[QName]] = MappingProxyType(
            {atom: self.unqualified[atom] for atom in sorted(self.unqualified, key=_path_sort_key)}
        )
        decl_bare_ways: Mapping[int, Mapping[NameAtom, Mapping[QName, frozenset[ImportWay]]]] = (
            MappingProxyType(
                {
                    node_id: _frozen_tables(members)
                    for node_id, members in self.decl_bare_ways.items()
                }
            )
        )
        object.__setattr__(self, "contributions", contributions)
        object.__setattr__(self, "unqualified", unqualified)
        unqualified_routes: Mapping[NameAtom, frozenset[BareRoute]] = MappingProxyType(
            dict(self.unqualified_routes)
        )
        decl_bare_routes = _frozen_tables(self.decl_bare_routes)
        decl_scope_routes = _frozen_tables(self.decl_scope_routes)
        object.__setattr__(self, "decl_bare_ways", decl_bare_ways)
        object.__setattr__(self, "unqualified_routes", unqualified_routes)
        object.__setattr__(self, "decl_bare_routes", decl_bare_routes)
        object.__setattr__(self, "decl_scope_routes", decl_scope_routes)
        unqualified_ways = _frozen_tables(self.unqualified_ways)
        decl_tail_beneath = _frozen_tables(self.decl_tail_beneath)
        object.__setattr__(self, "unqualified_ways", unqualified_ways)
        object.__setattr__(self, "decl_tail_beneath", decl_tail_beneath)
        scope_origins_by_route: Mapping[BareRoute, ScopeOrigins] = MappingProxyType(
            dict(self.scope_origins_by_route)
        )
        object.__setattr__(self, "scope_origins_by_route", scope_origins_by_route)
        suffix: dict[tuple[str, ...], set[ModuleId]] = {}
        anchored: dict[tuple[str, ...], set[ModuleId]] = {}
        for module, contribution in contributions.items():
            if contribution.path_enabled:
                for index in range(len(module.segments)):
                    suffix.setdefault(module.segments[index:], set()).add(module)
                anchored.setdefault(module.segments, set()).add(module)
            for alias in contribution.aliases:
                suffix.setdefault((alias,), set()).add(module)
        object.__setattr__(self, "suffix_routes", _frozen_routes(suffix))
        object.__setattr__(self, "anchored_routes", _frozen_routes(anchored))
        object.__setattr__(
            self,
            "maximum_depth",
            _measure_import_env_depth(self) if _geometry_depth is None else _geometry_depth,
        )


@dataclass(slots=True)
class _RouteAccumulator:
    members: Mapping[NameAtom, QName] = field(default_factory=dict)
    scope_paths: set[NameAtom] = field(default_factory=set)
    member_ways: dict[NameAtom, frozenset[ImportWay]] = field(default_factory=dict)
    decls: set[int] = field(default_factory=set)

    def freeze(self) -> RouteSurface:
        """The surface accumulated."""
        return RouteSurface(
            self.members,
            frozenset(self.scope_paths),
            dict(self.member_ways),
            frozenset(self.decls),
        )


@dataclass(slots=True)
class _ContributionAccumulator:
    geometry: _ExportGeometry
    path_enabled: bool = False
    routes: dict[str | None, _RouteAccumulator] = field(default_factory=dict)


def matching_atoms(surface: Iterable[NameAtom], prefix: PathAtom) -> tuple[NameAtom, ...]:
    """Return every atom of *surface* that a selection *prefix* reaches."""
    return tuple(atom for atom in surface if _path(atom)[: len(prefix)] == prefix)


def _selected_public_atoms(
    items: tuple[ImportItem, ...],
    exports: Iterable[NameAtom],
    scope_exports: Iterable[NameAtom],
) -> tuple[tuple[NameAtom, ...], tuple[NameAtom, ...]]:
    """Expand selected declaration atoms and independent scope identities.

    An item naming nothing selects nothing (:func:`validate_import_items`).
    """
    matched_exports: dict[NameAtom, None] = {}
    matched_scopes: dict[NameAtom, None] = {}
    for item in items:
        prefix = _item_path(item)
        for atom in matching_atoms(exports, prefix):
            matched_exports[atom] = None
        for atom in matching_atoms(scope_exports, prefix):
            matched_scopes[atom] = None
    return tuple(matched_exports), tuple(matched_scopes)


def exported_hint(path: PathAtom, exported: Iterable[PathAtom]) -> str:
    """The advice for *path*, none of the *exported* paths of its module.

    The exported paths ending in its name, else the names beside it spelled like it, else them all.
    """
    paths = sorted({declared[:end] for declared in exported for end in range(1, len(declared) + 1)})
    same = ["::".join(declared) for declared in paths if declared[-1] == path[-1]]
    if same:
        return spelled_hint(same)
    beside = ["::".join(declared) for declared in paths if declared[:-1] == path[:-1]]
    return name_hint("::".join(path), beside, "it exports")


def validate_import_items(
    decls: tuple[ImportDecl, ...],
    targets: Mapping[int, ImportTarget],
    exports: Mapping[ModuleId, Mapping[NameAtom, QName]],
    scope_exports: Mapping[ModuleId, Mapping[NameAtom, ScopeOrigins]],
    aliases: Collection[QName],
    unreadable_value: Callable[[QName], bool] = lambda _qname: False,
) -> None:
    """Reject the first ``hiding`` or tail item of *decls* naming nothing its module exports.

    An item beneath one of the exported *aliases* names a path beneath the
    alias's target, which scope reads. A tail item may not bind a value of
    *unreadable_value* (every value but a ``builtin def``) or a scope under
    a name it could never be read as (:func:`reject_unreadable_binding_name`).
    """
    for decl in decls:
        for module in target_modules(targets[decl.node_id]):
            module_exports = exports[module]
            for item in (*decl.hidden, *(decl.tail or ())):
                prefix = _item_path(item)
                if (
                    not matching_atoms(module_exports, prefix)
                    and not matching_atoms(scope_exports[module], prefix)
                    and alias_prefix(prefix, module_exports, aliases) is None
                ):
                    raise UnknownMemberError(
                        spell_declaration(module, prefix),
                        span=decl.span,
                        repair=MissRepair.NOT_EXPORTED,
                        advice=exported_hint(
                            prefix, map(_path, (*module_exports, *scope_exports[module]))
                        ),
                    )
            for item in decl.tail or ():
                path = _item_path(item)
                bound = item.rename or (path[0] if len(path) == 1 else None)
                if bound is not None:
                    declared = module_exports.get(_atom(path))
                    reject_unreadable_binding_name(
                        bound,
                        decl.span,
                        unreadable_value=lambda: (
                            declared is not None and unreadable_value(declared)
                        ),
                        is_qualifier=lambda: (
                            declared is None and _atom(path) in scope_exports[module]
                        ),
                    )


def alias_prefix(
    path: PathAtom, exports: Mapping[NameAtom, QName], aliases: Collection[QName]
) -> tuple[QName, PathAtom] | None:
    """The exported alias the longest proper prefix of *path* names, and the rest; if any."""
    for end in range(len(path) - 1, 0, -1):
        qname = exports.get(_atom(path[:end]))
        if qname is not None and qname in aliases:
            return qname, path[end:]
    return None


def _item_declarations(
    items: tuple[ImportItem, ...],
    module: ModuleId,
    exports: Mapping[NameAtom, QName],
    scopes: Mapping[NameAtom, ScopeOrigins],
    aliases: Collection[QName],
    span: SourceSpan,
) -> tuple[ItemDeclaration, ...]:
    """The declarations *items* name in *module*: an export, a path beneath an alias, or a scope.

    A scope is named by its own path; what lies beneath it is removed with it.
    """
    named: list[ItemDeclaration] = []
    for item in items:
        path = _item_path(item)
        exported = exports.get(_atom(path))
        found = (exported, ()) if exported is not None else alias_prefix(path, exports, aliases)
        if found is not None:
            named.append(ItemDeclaration(module, path, *found, span))
        named.extend(
            ItemDeclaration(module, path, origin, (), span)
            for origin in sorted(scopes.get(_atom(path), ()), key=_origin_sort_key)
        )
    return tuple(named)


def _tail_beneath_exposures(
    items: tuple[ImportItem, ...],
    module: ModuleId,
    exports: Mapping[NameAtom, QName],
    withheld: Mapping[NameAtom, frozenset[QName]],
    aliases: Collection[QName],
    span: SourceSpan,
) -> dict[NameAtom, set[ItemDeclaration]]:
    """The spellings tail *items* naming a path beneath an alias *module* exports expose.

    Each exposes its path, and a renamed one its rename too; each carries what
    the module's export ``hiding`` withholds beneath the alias (*withheld*).
    """
    exposures: dict[NameAtom, set[ItemDeclaration]] = {}
    for item in items:
        path = _item_path(item)
        if matching_atoms(exports, path):
            continue
        beneath = alias_prefix(path, exports, aliases)
        if beneath is None:
            continue
        alias, rest = beneath
        named = ItemDeclaration(
            module,
            path,
            alias,
            rest,
            span,
            withheld.get(_atom(path[: len(path) - len(rest)]), frozenset()),
        )
        spellings: list[PathAtom] = [path] if item.rename is None else [path, (item.rename,)]
        for exposed in spellings:
            exposures.setdefault(_atom(exposed), set()).add(named)
    return exposures


def _tail_exposures(
    decl: ImportDecl, selected: tuple[NameAtom, ...]
) -> tuple[tuple[NameAtom, NameAtom], ...]:
    """Return the bare spellings a tailed import exposes of *selected*, paired with their sources.

    Serves both namespaces: declarations look their ``QName`` up from the
    module's export map, named scopes carry only the surface path.
    """
    if decl.tail is None:
        return ()
    result: dict[tuple[NameAtom, NameAtom], None] = {}
    for source in selected:
        result[(source, source)] = None
        source_path = _path(source)
        for item in decl.tail:
            prefix = _item_path(item)
            if item.rename is not None and source_path[: len(prefix)] == prefix:
                exposed = _atom((item.rename, *source_path[len(prefix) :]))
                result[(exposed, source)] = None
    return tuple(result)


def target_modules(target: ImportTarget) -> tuple[ModuleId, ...]:
    """The modules an import of *target* names."""
    return (
        (target.module,)
        if isinstance(target, SingleTarget)
        else tuple(sorted(target.modules, key=ModuleId.path_str))
    )


def _with_vanished_ancestors(
    source: NameAtom,
    origins: ScopeOrigins,
    exports: Mapping[NameAtom, QName],
    scopes: Mapping[NameAtom, ScopeOrigins],
) -> ScopeOrigins:
    """*origins*, an unexported atom *source*'s declarations, and the scopes and types above them.

    Those of its prefixes neither *exports* nor *scopes* hold: what an importer
    derives as the qualifier of *source* is as removed as *source*. A prefix
    corresponds to the origin's prefix aligned from the end, as the origin may
    be spelled by a region or a rename.
    """
    path = _path(source)
    vanished = [
        length
        for length in range(1, len(path))
        if _atom(path[:length]) not in exports and _atom(path[:length]) not in scopes
    ]
    return origins | frozenset(
        (module, _atom(origin_path[:kept]))
        for module, atom in origins
        for origin_path in (_path(atom),)
        for length in vanished
        if 0 < (kept := len(origin_path) - len(path) + length) < len(origin_path)
    )


@dataclass(frozen=True, slots=True)
class _ExportGeometry:
    """Owned surface data only; alias readings and import provenance never enter this cache."""

    exports: Mapping[NameAtom, QName]
    scopes: Mapping[NameAtom, ScopeOrigins]
    withheld: Mapping[NameAtom, frozenset[QName]]
    reached: Mapping[NameAtom, Mapping[QName, frozenset[QName]]]
    members: Mapping[NameAtom, QName]
    hidden_sets: frozenset[frozenset[QName]]
    scope_routes: Mapping[BareRoute, ScopeOrigins]
    maximum_depth: int


# Keep only the latest surface per module, bounded across unrelated graphs.
_EXPORT_GEOMETRIES: OrderedDict[ModuleId, _ExportGeometry] = OrderedDict()
_EXPORT_GEOMETRIES_LOCK = Lock()
_EMPTY_SURFACE: Mapping[NameAtom, frozenset[QName]] = MappingProxyType({})
_NOTHING_WITHHELD: Mapping[ModuleId, Mapping[NameAtom, frozenset[QName]]] = MappingProxyType({})


def _same_surface[V](current: Mapping[NameAtom, V], frozen: Mapping[NameAtom, V]) -> bool:
    """Validate content and immutable value identities, even when a mutable map keeps its id."""
    return current == frozen and all(current[atom] is value for atom, value in frozen.items())


def _export_geometry(
    module: ModuleId,
    exports: Mapping[NameAtom, QName],
    scopes: Mapping[NameAtom, ScopeOrigins],
    withheld: Mapping[NameAtom, frozenset[QName]],
) -> _ExportGeometry:
    with _EXPORT_GEOMETRIES_LOCK:
        cached = _EXPORT_GEOMETRIES.get(module)
    # Mapping equality may run caller code; validate and compute outside the lock.
    if (
        cached is not None
        and _same_surface(exports, cached.exports)
        and _same_surface(scopes, cached.scopes)
        and _same_surface(withheld, cached.withheld)
    ):
        with _EXPORT_GEOMETRIES_LOCK:
            if _EXPORT_GEOMETRIES.get(module) is cached:
                _EXPORT_GEOMETRIES.move_to_end(module)
        return cached
    frozen_exports = _ordered_members(exports)
    frozen_scopes = MappingProxyType(dict(scopes))
    frozen_withheld = MappingProxyType(dict(withheld))
    reached = {
        source: {qname: frozen_withheld.get(source, frozenset())}
        for source, qname in frozen_exports.items()
    }
    for source, origins in frozen_withheld.items():
        if source not in frozen_exports:
            reached[source] = dict.fromkeys(
                sorted(origins, key=_origin_sort_key),
                _with_vanished_ancestors(source, origins, frozen_exports, frozen_scopes),
            )
    members = _ordered_members(
        {source: qname for source, by_qname in reached.items() for qname in by_qname}
    )
    atoms = [*frozen_exports, *members, *frozen_scopes]
    atoms.extend(atom for origins in frozen_scopes.values() for _, atom in origins)
    geometry = _ExportGeometry(
        frozen_exports,
        frozen_scopes,
        frozen_withheld,
        MappingProxyType(
            {source: MappingProxyType(origins) for source, origins in reached.items()}
        ),
        members,
        frozenset(hidden for origins in reached.values() for hidden in origins.values()),
        MappingProxyType({(module, _path(source)): origins for source, origins in scopes.items()}),
        max((len(_path(atom)) for atom in atoms), default=0),
    )
    with _EXPORT_GEOMETRIES_LOCK:
        _EXPORT_GEOMETRIES[module] = geometry
        _EXPORT_GEOMETRIES.move_to_end(module)
        if len(_EXPORT_GEOMETRIES) > 128:
            _EXPORT_GEOMETRIES.popitem(last=False)
    return geometry


def build_import_env(
    decls: tuple[ImportDecl, ...],
    targets: Mapping[int, ImportTarget],
    exports: Mapping[ModuleId, Mapping[NameAtom, QName]],
    scope_exports: Mapping[ModuleId, Mapping[NameAtom, ScopeOrigins]],
    aliases: Collection[QName] = (),
    withheld: Mapping[ModuleId, Mapping[NameAtom, frozenset[QName]]] = _NOTHING_WITHHELD,
) -> ImportEnv:
    """Build route and implicit-tail contributions for import declarations.

    A region-scoped declaration still contributes qualifier routes module-wide,
    but its implicit tail's bare atoms are recorded in ``decl_bare_ways`` so the
    scope pass can narrow them to that region. *aliases* are the program's
    type aliases, beneath whose exports a ``hiding`` item may name a path.
    *withheld* holds, per module, what its export ``hiding`` removes beneath
    each re-exported atom: every atom an import brings is a way of its own
    (:class:`ImportWay`), carrying what that atom withholds. An atom there the
    module does not export is one its export ``hiding`` removed, with its
    declarations: the import brings it like any export, withholding them.
    """
    accumulators: dict[ModuleId, _ContributionAccumulator] = {}
    root_bare: dict[NameAtom, dict[QName, frozenset[ImportWay]]] = {}
    decl_bare: dict[int, dict[NameAtom, dict[QName, frozenset[ImportWay]]]] = {}
    root_bare_routes: dict[NameAtom, set[BareRoute]] = {}
    decl_bare_routes: dict[int, dict[NameAtom, set[BareRoute]]] = {}
    decl_scope_routes: dict[int, dict[NameAtom, set[BareRoute]]] = {}
    decl_hiding: dict[int, list[ItemDeclaration]] = {}
    decl_tail_beneath: dict[int, dict[NameAtom, set[ItemDeclaration]]] = {}
    scope_origins_by_route: dict[BareRoute, ScopeOrigins] = {}
    maximum_depth = 0
    for decl in decls:
        target = targets[decl.node_id]
        modules = target_modules(target)
        for module in modules:
            geometry = _export_geometry(
                module, exports[module], scope_exports[module], withheld.get(module, _EMPTY_SURFACE)
            )
            module_exports = geometry.exports
            module_scopes = geometry.scopes
            module_withheld = geometry.withheld
            maximum_depth = max(maximum_depth, geometry.maximum_depth)
            named = _item_declarations(
                decl.hidden, module, module_exports, module_scopes, aliases, decl.span
            )
            if named:
                decl_hiding.setdefault(decl.node_id, []).extend(named)
            reached = geometry.reached
            # Ways carry only declaration identity and immutable withholding;
            # members reached the same way can share one value.
            ways = {
                hidden: frozenset({ImportWay(decl.node_id, hidden)})
                for hidden in geometry.hidden_sets
            }
            if decl.tail is None:
                selected_exports: tuple[NameAtom, ...] = ()
                selected_scopes: tuple[NameAtom, ...] = ()
            elif not decl.tail:
                selected_exports = tuple(reached)
                selected_scopes = tuple(module_scopes)
            else:
                selected_exports, selected_scopes = _selected_public_atoms(
                    decl.tail, reached, module_scopes
                )
                beneath = _tail_beneath_exposures(
                    decl.tail, module, module_exports, module_withheld, aliases, decl.span
                )
                for exposed, items in beneath.items():
                    maximum_depth = max(maximum_depth, *(len(item.item) for item in items))
                    decl_tail_beneath.setdefault(decl.node_id, {}).setdefault(
                        exposed, set()
                    ).update(items)
            acc = accumulators.setdefault(module, _ContributionAccumulator(geometry))
            if decl.alias is None:
                acc.path_enabled = True
            brought = acc.routes.setdefault(
                decl.alias,
                _RouteAccumulator(members=geometry.members, scope_paths=set(module_scopes)),
            )
            brought.decls.add(decl.node_id)
            for source, by_qname in reached.items():
                for qname, withheld_by_source in by_qname.items():
                    _add_ways(brought.member_ways, source, ways[withheld_by_source])
            scope_origins_by_route.update(geometry.scope_routes)
            for exposed, source in _tail_exposures(decl, selected_exports):
                route = (module, _path(source))
                for qname, withheld_by_source in reached[source].items():
                    way = ways[withheld_by_source]
                    if decl.scope_path:
                        _add_ways(
                            decl_bare.setdefault(decl.node_id, {}).setdefault(exposed, {}),
                            qname,
                            way,
                        )
                        decl_bare_routes.setdefault(decl.node_id, {}).setdefault(
                            exposed, set()
                        ).add(route)
                    else:
                        _add_ways(root_bare.setdefault(exposed, {}), qname, way)
                        root_bare_routes.setdefault(exposed, set()).add(route)
            for exposed, source in _tail_exposures(decl, selected_scopes):
                decl_scope_routes.setdefault(decl.node_id, {}).setdefault(exposed, set()).add(
                    (module, _path(source))
                )

    contributions: dict[ModuleId, ModuleContribution] = {}
    for module, acc in accumulators.items():
        contributions[module] = ModuleContribution(
            module,
            acc.geometry.members,
            acc.path_enabled,
            frozenset(route for route in acc.routes if route is not None),
            {route: surface.freeze() for route, surface in acc.routes.items()},
            acc.geometry.exports,
            _geometry=acc.geometry,
        )
    return ImportEnv(
        contributions=contributions,
        unqualified={name: frozenset(qnames) for name, qnames in root_bare.items()},
        unqualified_ways=root_bare,
        decl_hiding={node_id: tuple(named) for node_id, named in decl_hiding.items()},
        decl_tail_beneath={
            node_id: {exposed: frozenset(items) for exposed, items in exposures.items()}
            for node_id, exposures in decl_tail_beneath.items()
        },
        decl_bare_ways=decl_bare,
        unqualified_routes={atom: frozenset(routes) for atom, routes in root_bare_routes.items()},
        decl_bare_routes={
            node_id: {atom: frozenset(routes) for atom, routes in members.items()}
            for node_id, members in decl_bare_routes.items()
        },
        decl_scope_routes={
            node_id: {atom: frozenset(routes) for atom, routes in members.items()}
            for node_id, members in decl_scope_routes.items()
        },
        scope_origins_by_route=scope_origins_by_route,
        _geometry_depth=maximum_depth,
    )


def _add_ways[K](target: dict[K, frozenset[ImportWay]], key: K, ways: frozenset[ImportWay]) -> None:
    previous = target.get(key)
    target[key] = ways if previous is None else previous | ways


def qualifier_candidates(
    env: ImportEnv, qualifier: tuple[str, ...], *, anchored: bool
) -> tuple[ModuleId, ...]:
    return (env.anchored_routes if anchored else env.suffix_routes).get(qualifier, ())


def contribution_routes(
    contribution: ModuleContribution,
) -> tuple[tuple[tuple[str, ...], bool], ...]:
    routes: list[tuple[tuple[str, ...], bool]] = [
        ((alias,), False) for alias in sorted(contribution.aliases)
    ]
    if contribution.path_enabled:
        routes.extend(
            (contribution.module.segments[index:], False)
            for index in range(len(contribution.module.segments))
        )
        routes.append((contribution.module.segments, True))
    return tuple(routes)


def _matching_contribution_routes(
    contribution: ModuleContribution,
    qualifier: tuple[str, ...],
    *,
    anchored: bool,
) -> tuple[str | None, ...]:
    """Return matching alias names, using ``None`` for the module-path route."""
    routes: list[str | None] = []
    if not anchored and len(qualifier) == 1 and qualifier[0] in contribution.routes:
        routes.append(qualifier[0])
    path_matches = (
        qualifier == contribution.module.segments
        if anchored
        else any(
            contribution.module.segments[index:] == qualifier
            for index in range(len(contribution.module.segments))
        )
    )
    if contribution.path_enabled and path_matches:
        routes.append(None)
    return tuple(routes)


def _qualifier_routes(
    env: ImportEnv, qualifier: tuple[str, ...], *, anchored: bool
) -> Iterator[tuple[ModuleId, tuple[RouteSurface, ...]]]:
    """Yield each module *qualifier* names with the surfaces of its matching import routes."""
    for module in qualifier_candidates(env, qualifier, anchored=anchored):
        contribution = env.contributions[module]
        routes = _matching_contribution_routes(contribution, qualifier, anchored=anchored)
        yield module, tuple(contribution.routes.get(route, _NO_SURFACE) for route in routes)


def qualifier_members(
    env: ImportEnv, qualifier: tuple[str, ...], *, anchored: bool = False
) -> tuple[tuple[ModuleId, Mapping[NameAtom, QName]], ...]:
    """Return each imported route's public members without choosing a route."""
    return tuple(
        (
            module,
            MappingProxyType(
                {atom: qname for surface in surfaces for atom, qname in surface.members.items()}
            ),
        )
        for module, surfaces in _qualifier_routes(env, qualifier, anchored=anchored)
        if surfaces
    )


def qualifier_member_ways(
    env: ImportEnv, qualifier: tuple[str, ...], member: NameAtom, *, anchored: bool = False
) -> dict[QName, frozenset[ImportWay]]:
    """Return what each import route *qualifier* names reaches as *member*.

    Each with the ways import declarations contribute it on those routes.
    """
    found: dict[QName, frozenset[ImportWay]] = {}
    for _module, surfaces in _qualifier_routes(env, qualifier, anchored=anchored):
        for surface in surfaces:
            qname = surface.members.get(member)
            if qname is not None:
                found[qname] = found.get(qname, frozenset()) | surface.member_ways[member]
    return found


def qualifier_exposures(
    env: ImportEnv, qualifier: tuple[str, ...], *, anchored: bool = False
) -> Iterator[Exposure]:
    """Yield every member the import routes *qualifier* names reach."""
    exposed = {
        member: qualifier_member_ways(env, qualifier, member, anchored=anchored)
        for _module, members in qualifier_members(env, qualifier, anchored=anchored)
        for member in members
    }
    for member, reached in exposed.items():
        for qname, ways in reached.items():
            yield member, qname, ways


def unqualified_exposures(env: ImportEnv) -> Iterator[Exposure]:
    """Yield every root bare atom the root-position import tails expose."""
    for atom, reached in env.unqualified_ways.items():
        for qname, ways in reached.items():
            yield atom, qname, ways


def import_env_depth(env: ImportEnv) -> int:
    """The segment count of the longest path *env* names or exposes, a module route excluded."""
    return env.maximum_depth


def _measure_import_env_depth(env: ImportEnv) -> int:
    """Measure directly constructed environments without a shared geometry summary."""
    atoms: list[NameAtom] = [*env.unqualified, *env.unqualified_ways, *env.unqualified_routes]
    for table in (env.decl_bare_ways, env.decl_bare_routes, env.decl_scope_routes):
        atoms.extend(atom for members in table.values() for atom in members)
    for exposures in env.decl_tail_beneath.values():
        for atom, items in exposures.items():
            atoms.append(atom)
            atoms.extend(item.item for item in items)
    atoms.extend(route[1] for route in env.scope_origins_by_route)
    atoms.extend(atom for origins in env.scope_origins_by_route.values() for _, atom in origins)
    for contribution in env.contributions.values():
        atoms.extend((*contribution.members, *contribution.exports))
        for surface in contribution.routes.values():
            atoms.extend((*surface.members, *surface.scope_paths))
    return max((len(_path(atom)) for atom in atoms), default=0)


def qualifier_scope_paths(
    env: ImportEnv, qualifier: tuple[str, ...], *, anchored: bool = False
) -> tuple[tuple[ModuleId, frozenset[NameAtom], frozenset[ImportWay]], ...]:
    """Return named-scope identities visible through each matching import route.

    Each with the ways the import declarations of those routes reach them by.
    """
    return tuple(
        (
            module,
            frozenset(path for surface in surfaces for path in surface.scope_paths),
            frozenset(ImportWay(node_id) for surface in surfaces for node_id in surface.decls),
        )
        for module, surfaces in _qualifier_routes(env, qualifier, anchored=anchored)
    )
