"""Reading ``use`` declarations: what each exposes, read where it is written, whenever used.

A use names a target path, read as written where the use is -- only the
uses written before it visible meanwhile -- and exposes paths beneath it in
its region and the regions nested in it. :class:`UseReader` answers what a
module's uses expose for the module's path reads (:mod:`agnette.agl.scope.lookup`),
which in turn read the uses: :class:`UseSources` is what it reads of them.
"""

from __future__ import annotations

import heapq
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from typing import Protocol, cast
from weakref import proxy

from agnette.agl.diagnostics import HiddenMemberError
from agnette.agl.modules.ids import ModuleId, render_route_member
from agnette.agl.scope.hiding import (
    NOT_HIDDEN,
    Origin,
    beneath_hiding,
    hidden_keys,
    unremoved,
)
from agnette.agl.scope.lookup import (
    Candidate,
    LookupKind,
    PathSources,
    QualifiedTarget,
    lookup_hidden,
    lookup_reached,
    spelled_origins,
)
from agnette.agl.scope.read_memo import KeptRead, ReadMemo, ValueReads
from agnette.agl.scope.symbols import (
    BinderKind,
    ContributionLayer,
    DeclarationKey,
    MissRepair,
    QName,
    ScopeNode,
    ScopePath,
    UnknownMemberError,
    UnknownQualifierError,
    atom_under_prefix,
    contribution_origin,
    import_item_spellings,
    reject_unreadable_binding_name,
    to_bare_path,
)
from agnette.agl.scope.symbols import declaration_qname as _key_qname
from agnette.agl.scope.symbols import import_item_path as _item_path
from agnette.agl.scope.symbols import qname_declaration as _qname_decl_key
from agnette.agl.scope.symbols import to_bare_atom as _bare_atom
from agnette.agl.scope.type_owners import TypeOwnerIndex
from agnette.agl.syntax.nodes import QualifierAnchor, QualifierChain, QualifierSegment, UseDecl


class _UseReads:
    """What reads have learned each ``use`` reaches, by declaration and path.

    A use's reach depends only on the uses written before it and on the
    module's own values, so once the module's tables are complete
    (:meth:`UseReader.share_reads`) every read shares what it learns, until
    a walk binds a value that it read.
    """

    def __init__(self, reads: ValueReads) -> None:
        self.reached = ReadMemo[tuple[int, ScopePath, LookupKind], tuple[Candidate, ...]](reads)
        self.origins = ReadMemo[tuple[int, ScopePath], frozenset[Origin]](reads)
        self.beneath = ReadMemo[tuple[int, str], bool](reads)
        # How far each glob list was scanned for the globs a name lies beneath, and those it found.
        self.scans: dict[Hashable, _GlobScan] = {}

    def forget(self, key: Hashable) -> None:
        """Forget the glob scan kept under *key*."""
        self.scans.pop(key, None)


class _GlobScan(KeptRead):
    """The globs of one layer a first name lies beneath, among the candidates already asked.

    The candidates are the globs that can expose the name (:meth:`_UseIndex.candidates`):
    the first *named* of those listed under it and the first *loose* of the unlisted.
    """

    __slots__ = ("found", "loose", "named")

    def __init__(self, table: _UseReads, key: tuple[int, str]) -> None:
        super().__init__(table, key)
        self.named = 0
        self.loose = 0
        self.found: list[tuple[int, UseDecl]] = []


def _use_target(decl: UseDecl) -> ScopePath:
    """The path *decl* names as its target, beneath its anchor."""
    return tuple(segment.name for segment in decl.target)


def _first_names(decl: UseDecl) -> frozenset[str] | None:
    """The first names of the paths *decl* can expose; ``None`` when any (a glob).

    A path it exposes starts with its alias, its target's last name (a
    single-item rename), a tail item's first name, or a tail item's rename.
    """
    if decl.tail is None:
        target = _use_target(decl)
        names = {decl.alias} if decl.alias is not None else set()
        if len(target) > 1:
            names.add(target[-1])
        return frozenset(names)
    if not decl.tail:
        return None
    names = set()
    for item in decl.tail:
        names.add(_item_path(item)[0])
        if item.rename is not None:
            names.add(item.rename)
    return frozenset(names)


class _UseIndex:
    """One layer's uses, indexed by the first names of the paths each can expose.

    A path is exposed by a use only through its first name, so a read of a path
    visits the uses indexed under that name and the globs, not every use.
    Follows the layer's list as the resolver appends to it.
    """

    def __init__(self, layer: ScopeNode) -> None:
        self._layer = layer
        self._count = 0
        self._named: dict[str, list[tuple[int, UseDecl]]] = {}
        self._any: list[tuple[int, UseDecl]] = []
        # The globs sorted by the first names they can expose: listed under each, or
        # unlisted ("loose") when any. All are in writing order.
        self._classified = 0
        self._listed: dict[str, list[tuple[int, UseDecl]]] = {}
        self._loose: list[tuple[int, UseDecl]] = []

    def classify(
        self, horizon: int | None, names_of: Callable[[UseDecl], frozenset[str] | None]
    ) -> None:
        """Sort the globs written before *horizon* by the first names *names_of* gives them.

        ``None`` names leave a glob loose. Asking *names_of* for a glob reads only the
        uses before it, so it never classifies the glob it is asked about.
        """
        self._catch_up()
        while self._classified < len(self._any):
            entry = self._any[self._classified]
            if horizon is not None and entry[1].node_id >= horizon:
                break
            names = names_of(entry[1])
            if names is None:
                self._loose.append(entry)
            else:
                for name in names:
                    self._listed.setdefault(name, []).append(entry)
            self._classified += 1

    def candidates(self, first: str) -> tuple[list[tuple[int, UseDecl]], list[tuple[int, UseDecl]]]:
        """The classified globs that can expose a path starting with *first*: listed, loose."""
        return self._listed.get(first, []), self._loose

    def matching(
        self, first: str, globs: Iterable[tuple[int, UseDecl]] | None = None
    ) -> list[UseDecl]:
        """The layer's uses that can expose a path starting with *first*, in writing order.

        Among the globs, only *globs* when given.
        """
        self._catch_up()
        named = self._named.get(first, [])
        return [decl for _, decl in heapq.merge(named, self._any if globs is None else globs)]

    def _catch_up(self) -> None:
        """Index the uses the resolver appended since."""
        uses = self._layer.uses
        for position in range(self._count, len(uses)):
            decl = uses[position]
            names = _first_names(decl)
            if names is None:
                self._any.append((position, decl))
            else:
                for name in names:
                    self._named.setdefault(name, []).append((position, decl))
        self._count = len(uses)


def spelled_through(decl: UseDecl, earlier: UseDecl) -> bool:
    """Whether *decl* spells its target through the name *earlier* introduces.

    Such a use reads its target through *earlier*, so it never replaces it.
    """
    return not decl.anchored and not decl.current_module and decl.target[0].name == earlier.alias


def _use_route(decl: UseDecl, names: ScopePath) -> tuple[str, ...] | None:
    """The module route *names*, beneath *decl*'s anchor, spell alone; ``None`` for a path."""
    if len(names) == 1 and not decl.current_module and (decl.anchored or "/" in names[0]):
        return tuple(names[0].split("/"))
    return None


def _use_chain(decl: UseDecl, names: ScopePath) -> QualifierChain:
    """Spell *names* beneath *decl*'s anchor as a chain written where *decl* is."""
    anchor = (
        QualifierAnchor.CURRENT_MODULE
        if decl.current_module
        else QualifierAnchor.MODULE
        if decl.anchored
        else None
    )
    return QualifierChain(
        anchor,
        tuple(QualifierSegment(name, None, decl.span, decl.node_id) for name in names[:-1]),
        names[-1],
        decl.span,
        decl.node_id,
    )


def _use_target_spelling(decl: UseDecl, member_path: ScopePath = ()) -> str:
    """Spell *decl*'s target, then *member_path* beneath it, as written."""
    names = (*(segment.name for segment in decl.target), *member_path)
    if decl.current_module:
        return render_route_member((), names)
    return render_route_member(tuple(names[0].split("/")), names[1:], anchored=decl.anchored)


class UseSources(PathSources, Protocol):
    """What reading a module's uses needs of the module, besides its path reads."""

    value_reads: ValueReads

    def fits(self, target: QualifiedTarget, kind: LookupKind) -> bool:
        """Whether *target* is a declaration of the kind a position takes."""
        ...

    def module_route_origins(
        self, route: tuple[str, ...], path: ScopePath, *, anchored: bool
    ) -> frozenset[Origin]:
        """The scopes and types module *route* reaches as *path* beneath it; itself for none."""
        ...

    def module_first_names(self, origin: QName) -> frozenset[str] | None:
        """The first names a path beneath *origin* can start with; ``None`` when not enumerated."""
        ...

    def removed_with(self, qname: QName) -> frozenset[DeclarationKey]:
        """What a ``hiding`` naming *qname* removes, by identity.

        The declaration itself, and what a path beneath it reaches.
        """
        ...


class UseReader:
    """The uses one module writes, and those a REPL session retained, as the module reads them.

    *scope_entity_kinds* is the kind of each of the module's own declarations.

    A retained REPL ``use`` is never re-validated: once its target vanishes it
    silently contributes nothing (validation covers only uses the entry writes).
    """

    def __init__(
        self,
        sources: UseSources,
        module_id: ModuleId,
        scope_nodes: Mapping[ScopePath, ScopeNode],
        scope_entity_kinds: Mapping[DeclarationKey, str],
        type_owners: TypeOwnerIndex,
    ) -> None:
        # The owning source reader keeps this helper alive, not the reverse.
        self._sources = cast(UseSources, proxy(sources))
        self._value_reads = sources.value_reads
        self._module_id = module_id
        self._scope_nodes = scope_nodes
        self._scope_entity_kinds = scope_entity_kinds
        self._type_owners = type_owners
        # The uses this entry writes; the others a REPL session retained.
        self._entry_ids: set[int] = set()
        # While a use's target is read, only the uses written before it are
        # visible (``_reading_use``); ``None`` when every use is.
        self._horizon: int | None = None
        # What the outermost read in progress has learned about each use.
        self._reads: _UseReads | None = None
        # What every read learned, once the tables are complete.
        self._shared: _UseReads | None = None
        # While the module's types are resolved (:meth:`resolving_types`), what reads learned
        # since the type-owner index last progressed, and where it stood.
        self._resolving_types = False
        self._provisional: tuple[tuple[int, int], _UseReads] | None = None
        # How many outermost reads began: what each learned is its own.
        self._outermost_reads = 0
        # Whether each use is a single-item rename, the target it names, and
        # the declarations its ``hiding`` removes.
        self._indexes: dict[int, _UseIndex] = {}
        self._renamed: dict[int, bool] = {}
        self._identities: dict[int, frozenset[QName]] = {}
        self._hidden_by = ReadMemo[int, frozenset[DeclarationKey]](self._value_reads)

    @property
    def horizon(self) -> int | None:
        """The use bounding what a read now sees; ``None`` when every use is visible."""
        return self._horizon

    @property
    def settled_view(self) -> bool:
        """Whether what a read now makes holds for later reads seeing the same uses.

        Every use visible, or the read in progress sharing what it learns.
        """
        return self._horizon is None or (self._shared is not None and self._reads is self._shared)

    @property
    def reading(self) -> tuple[int | None, int | None]:
        """The use bounding what a read now sees, and which outermost read it is part of.

        Reads sharing both see the same uses, and what the outermost read
        learned about them.
        """
        return self._horizon, None if self._reads is None else self._outermost_reads

    def write(self, layer: ScopeNode, decl: UseDecl) -> None:
        """Record *decl*, which this entry writes in *layer*."""
        layer.uses.append(decl)
        self._entry_ids.add(decl.node_id)

    @property
    def write_count(self) -> int:
        """How many uses this entry has written."""
        return len(self._entry_ids)

    def writes(self, decl: UseDecl) -> bool:
        """Whether this entry writes *decl*, rather than a REPL session retaining it."""
        return decl.node_id in self._entry_ids

    @contextmanager
    def _reading_use(self, decl: UseDecl) -> Iterator[_UseReads]:
        """Read what *decl* reaches: only the uses written before it are visible meanwhile.

        What one outermost read learns about every use is kept until it ends.
        """
        horizon, reads = self._horizon, self._reads
        if reads is None:
            self._outermost_reads += 1
            current = self._learned() or _UseReads(self._value_reads)
        else:
            current = reads
        self._horizon, self._reads = decl.node_id, current
        try:
            yield current
        finally:
            self._horizon, self._reads = horizon, reads

    @contextmanager
    def view(self, every_use: bool) -> Iterator[None]:
        """Read with every use visible, or, unless *every_use*, those the read in progress sees.

        The type-owner index, which keeps its answers, reads a declaration's
        with every use; a retained alias's current reach, which it does not
        keep, as the read asking for it.
        """
        horizon = self._horizon
        if every_use:
            self._horizon = None
        try:
            yield
        finally:
            self._horizon = horizon

    def visible(self, layer: ScopeNode) -> Iterator[UseDecl]:
        """Yield *layer*'s uses a read now sees.

        Within a use's read, only those written before it. A use an earlier
        REPL entry retained yields to one this entry writes in the same
        region replacing it (:meth:`_replacing`).
        """
        yield from self._seen(layer, layer.uses)

    def visible_exposing(self, layer: ScopeNode, relative: ScopePath) -> Iterator[UseDecl]:
        """Yield :meth:`visible` uses of *layer* that can expose a path starting as *relative*.

        Every visible use when *relative* is empty.
        """
        if not relative:
            yield from self.visible(layer)
            return
        index = self._indexes.get(id(layer))
        if index is None:
            index = self._indexes[id(layer)] = _UseIndex(layer)
        yield from self._seen(
            layer, index.matching(relative[0], self._globs_beneath(layer, relative))
        )

    def _globs_beneath(
        self, layer: ScopeNode, relative: ScopePath
    ) -> Iterable[tuple[int, UseDecl]] | None:
        """The visible globs of *layer* that can expose *relative*; ``None`` for every glob.

        A glob exposes a path only where its target can expose the first name
        (:meth:`_glob_names`), and one of several names only where its target reaches it
        (:meth:`_reaches_beneath_target`), which only those globs are asked, once per
        first name rather than on every path read. This keeps the reads of paths through
        many globs from multiplying.
        """
        learned = self._learned()
        if learned is None:
            return None
        reads = self._reads or learned
        first = relative[0]
        index = self._indexes[id(layer)]
        horizon = self._horizon
        index.classify(horizon, lambda decl: self._glob_names(layer.scope_path, decl))
        named, loose = index.candidates(first)
        if len(relative) < 2:
            return heapq.merge(named, loose)
        key = id(layer), first
        scan = reads.scans.get(key)
        if scan is None:
            scan = reads.scans[key] = _GlobScan(reads, key)
        with self._value_reads.computing(scan):
            while True:
                from_named = scan.named < len(named)
                from_loose = scan.loose < len(loose)
                if from_named and from_loose:
                    from_named = named[scan.named][0] < loose[scan.loose][0]
                elif not (from_named or from_loose):
                    break
                position, decl = named[scan.named] if from_named else loose[scan.loose]
                if horizon is not None and decl.node_id >= horizon:
                    break
                if self._reaches_beneath_target(layer.scope_path, decl, first):
                    scan.found.append((position, decl))
                if from_named:
                    scan.named += 1
                else:
                    scan.loose += 1
        return scan.found

    def _glob_names(self, site: ScopePath, decl: UseDecl) -> frozenset[str] | None:
        """The first names the paths beneath glob *decl*'s target can start with; ``None`` for any.

        Known when the target names imported modules' roots alone, whose surfaces are
        enumerated: no value binds a name there. Otherwise the target may name an own
        scope or a type, whose members change as the walk binds them.
        """
        with self._reading_use(decl):
            origins = self._use_path_origins(site, decl, _use_target(decl))
        names: set[str] = set()
        for origin in origins:
            exposed = self._sources.module_first_names(origin.qname)
            if exposed is None:
                return None
            names |= exposed
        return frozenset(names) if origins else None

    def _seen(self, layer: ScopeNode, uses: Iterable[UseDecl]) -> Iterator[UseDecl]:
        """Yield those of *uses*, written in *layer*, a read now sees."""
        horizon = self._horizon
        for decl in uses:
            if horizon is not None and decl.node_id >= horizon:
                continue
            if decl.node_id in self._entry_ids or not self._use_replaced(layer.scope_path, decl):
                yield decl

    def _use_replaced(self, site: ScopePath, decl: UseDecl) -> bool:
        """Whether this entry writes a visible use in region *site* replacing *decl*."""
        return bool(self._replacing(site, decl))

    def _replacing(self, site: ScopePath, decl: UseDecl) -> frozenset[int]:
        """The visible uses this entry writes in region *site* replacing *decl*.

        A rename replaces a rename to its name; any other use, one of the same
        target. Neither replaces a use it is spelled through (:func:`spelled_through`).
        """
        horizon = self._horizon
        written = [
            use
            for use in self._scope_nodes[site].uses
            if use.node_id in self._entry_ids
            and (horizon is None or use.node_id < horizon)
            and use.alias == decl.alias
            and not spelled_through(use, decl)
        ]
        if not written or decl.alias is not None:
            return frozenset(use.node_id for use in written)
        target = self.named_target(site, decl)
        return frozenset(use.node_id for use in written if self.named_target(site, use) == target)

    def replacements(self, layers: Iterable[ScopeNode]) -> dict[int, frozenset[int]]:
        """Each retained use of *layers* this entry replaces, with the uses replacing it.

        A REPL session drops a retained use once one of them is promoted.
        """
        return {
            decl.node_id: replacing
            for layer in layers
            for decl in layer.uses
            if decl.node_id not in self._entry_ids
            and (replacing := self._replacing(layer.scope_path, decl))
        }

    def named_target(self, site: ScopePath, decl: UseDecl) -> frozenset[QName]:
        """The scopes and types *decl*, a use renaming nothing written in region *site*, names."""
        found = self._identities.get(decl.node_id)
        if found is None:
            with self._reading_use(decl):
                found = unremoved(
                    self._use_path_origins(site, decl, _use_target(decl)), self._sources
                )
            self._identities[decl.node_id] = found
        return found

    def share_reads(self) -> None:
        """Share what reads learn among all later reads: the module's tables are complete."""
        self._shared = _UseReads(self._value_reads)

    @contextmanager
    def resolving_types(self) -> Iterator[None]:
        """Share what reads learn while the block, which changes no table, resolves types.

        A read presumes the types being resolved, so what it learns holds only until the
        type-owner index progresses.
        """
        self._resolving_types = True
        try:
            yield
        finally:
            self._resolving_types = False

    def _learned(self) -> _UseReads | None:
        """What an outermost read beginning now shares with others; ``None`` for nothing."""
        if self._shared is not None or not self._resolving_types:
            return self._shared
        progress = self._type_owners.progress
        if self._provisional is None or self._provisional[0] != progress:
            self._provisional = progress, _UseReads(self._value_reads)
        return self._provisional[1]

    def _use_renames(self, site: ScopePath, decl: UseDecl) -> bool:
        """Whether *decl*, written in region *site*, is a single-item rename.

        ``use P::m as A`` is ``use P::{m as A}`` when ``P::m`` is a
        declaration, and ``use T as A`` when ``T`` is a type; otherwise the
        alias names the whole target.
        """
        if decl.alias is None:
            return False
        found = self._renamed.get(decl.node_id)
        if found is None:
            with self._reading_use(decl):
                found = self._names_declaration(site, decl, _use_target(decl))
            self._renamed[decl.node_id] = found
        return found

    def _names_declaration(
        self, site: ScopePath, decl: UseDecl, names: ScopePath, owners_within: int | None = None
    ) -> bool:
        """Whether *names*, spelled beneath *decl*'s anchor in region *site*, is a declaration.

        A value or a type; a lone name can only be a type.
        """
        kinds = (LookupKind.VALUE, LookupKind.TYPE) if len(names) > 1 else (LookupKind.TYPE,)
        return any(
            self._use_path_reached(site, decl, names, kind, owners_within) for kind in kinds
        ) or self._pending_at(site, decl, names)

    def _binds_unreadable_value(
        self, site: ScopePath, decl: UseDecl, names: ScopePath, owners_within: int | None = None
    ) -> bool:
        """Whether *names* reaches a value other than a ``builtin def``."""
        return any(
            candidate.target.ref is None
            or not (
                candidate.target.ref.kind is BinderKind.function_binding
                and candidate.target.ref.is_builtin
            )
            for candidate in self._use_path_reached(
                site, decl, names, LookupKind.VALUE, owners_within
            )
        ) or self._pending_at(site, decl, names)

    def type_renames(self, site: ScopePath, decl: UseDecl) -> tuple[str, ...]:
        """The names *decl*, written in region *site*, renames a type as.

        A single-item rename of a type, and each tail item naming one under a
        name of its own; a rename of a module, a scope or another declaration
        renames no type.
        """
        target = _use_target(decl)
        with self._reading_use(decl):
            whole = (
                (decl.alias,)
                if decl.alias is not None
                and self._use_renames(site, decl)
                and self._use_path_reached(site, decl, target, LookupKind.TYPE)
                else ()
            )
            return whole + tuple(
                item.rename
                for item in decl.tail or ()
                if item.rename is not None
                and self._use_path_reached(
                    site, decl, (*target, *_item_path(item)), LookupKind.TYPE, len(target)
                )
            )

    def _pending_at(self, site: ScopePath, decl: UseDecl, names: ScopePath) -> bool:
        """Whether *names*, as *decl* in region *site* spells them, is an own member not yet bound.

        A non-static module installs a scoped let/var only where the walk
        reaches it. The scopes holding it are those *names* but the last
        spell, seen through renames, so this never depends on what is bound.
        """
        if len(names) < 2:
            return False
        return any(
            origin.qname[0] == self._module_id
            and self._scope_entity_kinds.get(
                (self._module_id, to_bare_path(origin.qname[1]), names[-1])
            )
            == "ordinary"
            for origin in self._use_path_origins(site, decl, names[:-1])
        )

    def _reaches_beneath_target(self, site: ScopePath, decl: UseDecl, name: str) -> bool:
        """Whether anything, removed or not, is reached as *name* beneath *decl*'s target.

        A longer path beneath the target reaches something only if its first
        name does, so a glob need not read the rest of a path it cannot start.
        Without this, each glob would read every longer path through every
        earlier glob, and the paths read would compose their subsets.
        """
        with self._reading_use(decl) as reads:
            names = (*_use_target(decl), name)
            return reads.beneath.get(
                (decl.node_id, name),
                lambda: (
                    any(
                        self._use_path_reached(site, decl, names, kind, keep_removed=True)
                        for kind in LookupKind
                    )
                    or bool(self._use_path_origins(site, decl, names))
                ),
            )

    def _use_rests(
        self, site: ScopePath, decl: UseDecl, relative: ScopePath
    ) -> tuple[ScopePath, ...]:
        """The paths beneath *decl*'s target it exposes as *relative* in region *site*.

        An alias stands for the target, a single-item rename adds the item
        under its own name, a glob every path,
        and a tail each path under an item, a renamed item under its rename
        too.
        """
        rests: dict[ScopePath, None] = {}
        if decl.tail is None:
            if relative[0] == decl.alias:
                rests[relative[1:]] = None
            target = _use_target(decl)
            if len(target) > 1 and relative[0] == target[-1] and self._use_renames(site, decl):
                rests[relative[1:]] = None
        elif not decl.tail:
            if len(relative) <= 1 or self._reaches_beneath_target(site, decl, relative[0]):
                rests[relative] = None
        else:
            for item in decl.tail:
                path = _item_path(item)
                if atom_under_prefix(_bare_atom(relative), path):
                    rests[relative] = None
                if relative[0] == item.rename:
                    rests[(*path, *relative[1:])] = None
        return tuple(rests)

    def _use_reached(
        self, site: ScopePath, decl: UseDecl, relative: ScopePath, kind: LookupKind
    ) -> tuple[Candidate, ...]:
        """What *decl*, written in region *site*, reaches of *kind* as *relative*.

        Each path beneath the target it exposes there is read as the use
        site reads the target spelled with it. Only a type the target's path
        reaches projects its member table there: a type the use exposes
        projects where the exposed path is read, a renamed one included.
        """
        with self._reading_use(decl) as reads:
            target = _use_target(decl)

            def read() -> tuple[Candidate, ...]:
                owners_within = len(target) - (1 if self._use_renames(site, decl) else 0)
                return tuple(
                    candidate
                    for rest in self._use_rests(site, decl, relative)
                    for candidate in self._use_path_reached(
                        site, decl, (*target, *rest), kind, owners_within, keep_removed=True
                    )
                )

            return reads.reached.get((decl.node_id, relative, kind), read)

    def exposure(
        self, site: ScopePath, decl: UseDecl, relative: ScopePath, kind: LookupKind
    ) -> Iterator[Candidate]:
        """What *decl*, written in region *site*, contributes of *kind* as *relative*."""
        for candidate in self._use_reached(site, decl, relative, kind):
            used = self._as_used(site, decl, candidate, alone=len(relative) == 1)
            if self._sources.fits(used.target, kind):
                yield used

    def _as_used(
        self, site: ScopePath, decl: UseDecl, candidate: Candidate, *, alone: bool
    ) -> Candidate:
        """*candidate* as *decl*, in region *site*, contributes it, exposed *alone* or owned.

        An alias segment selects a member of its target, read as written
        where the alias is declared. Exposed *alone* -- spelled by its own
        name, not beneath the alias -- that member is the target's own,
        whatever type arguments the alias applies it at. Each way it was
        reached also removes what the use's ``hiding`` names.
        """
        target = candidate.target
        declaration = candidate.origin.declaration
        key = target.key
        constructor = target.constructor
        member = None
        if alone and key is not None and constructor is not None and constructor.member is not None:
            owner = _qname_decl_key((key[0], _bare_atom(key[1])))
            member = self._type_owners.owner_member(owner, key[2])
        hiding = candidate.hiding
        if member is not None:
            target = QualifiedTarget(member.key, None, member)
            declaration = member.qname
            hiding = beneath_hiding(hiding, key, NOT_HIDDEN, member.key, self._sources)
        layer = ContributionLayer.USE
        removed = self._use_hidden(site, decl)
        hiding = frozenset(way | removed for way in hiding) if removed else hiding
        return Candidate(target, layer, contribution_origin(declaration, layer), hiding)

    def _use_hidden(self, site: ScopePath, decl: UseDecl) -> frozenset[DeclarationKey]:
        """What *decl*'s ``hiding``, read in region *site*, removes, by identity.

        Each declaration an item names, and what a path beneath it reaches.
        """
        target = _use_target(decl)

        def read() -> frozenset[DeclarationKey]:
            with self._reading_use(decl):
                return hidden_keys(
                    decl.hidden,
                    lambda item: self._named_declarations(site, decl, (*target, *_item_path(item))),
                    self._sources.removed_with,
                )

        return self._hidden_by.get(decl.node_id, read)

    def _named_declarations(self, site: ScopePath, decl: UseDecl, names: ScopePath) -> set[QName]:
        """The declarations and scopes *names*, spelled beneath *decl*'s anchor, names unremoved."""
        found = {
            _key_qname(key)
            for kind in LookupKind
            for candidate in self._use_path_reached(site, decl, names, kind)
            if (key := candidate.target.key) is not None
        }
        found |= {
            origin
            for origin in unremoved(self._use_path_origins(site, decl, names), self._sources)
            if origin[1]
        }
        return found

    def origins(self, site: ScopePath, decl: UseDecl, relative: ScopePath) -> frozenset[Origin]:
        """The scopes and types *decl*, written in region *site*, exposes as *relative*.

        A path holding a tail item names what the target's path there names;
        each also removed by what the use's ``hiding`` removes.
        """
        with self._reading_use(decl) as reads:
            target = _use_target(decl)

            def read() -> frozenset[Origin]:
                paths = [(*target, *rest) for rest in self._use_rests(site, decl, relative)]
                if any(
                    len(path := _item_path(item)) > len(relative)
                    and path[: len(relative)] == relative
                    for item in decl.tail or ()
                ):
                    paths.append((*target, *relative))
                removed = self._use_hidden(site, decl)
                return frozenset(
                    replace(origin, hiding=frozenset(way | removed for way in origin.hiding))
                    for path in paths
                    for origin in self._use_path_origins(site, decl, path)
                )

            return reads.origins.get((decl.node_id, relative), read)

    def name_references(
        self, site: ScopePath, decl: UseDecl
    ) -> dict[tuple[int, str], frozenset[QName]]:
        """Read each target/item spelling with *decl*'s declaration-time visibility."""
        references: dict[tuple[int, str], frozenset[QName]] = {}

        def record(node_id: int, names: ScopePath, owners_within: int | None = None) -> None:
            references[node_id, names[-1]] = frozenset(
                candidate.origin.declaration
                for kind in LookupKind
                for candidate in self._use_path_reached(site, decl, names, kind, owners_within)
            )

        target = _use_target(decl)
        with self._reading_use(decl):
            for end, segment in enumerate(decl.target, 1):
                record(segment.node_id, target[:end])
            references[decl.node_id, target[-1]] = references[decl.target[-1].node_id, target[-1]]
            for node_id, path in import_item_spellings((*(decl.tail or ()), *decl.hidden)):
                record(node_id, (*target, *path), len(target))
        return references

    def _use_path_reached(
        self,
        site: ScopePath,
        decl: UseDecl,
        names: ScopePath,
        kind: LookupKind,
        owners_within: int | None = None,
        *,
        keep_removed: bool = False,
    ) -> tuple[Candidate, ...]:
        """What *names*, spelled beneath *decl*'s anchor in region *site*, reaches of *kind*.

        With *owners_within*, only a type its first that many names reach
        projects; with *keep_removed*, the removed ones follow.
        """
        if _use_route(decl, names) is not None:
            return ()
        return lookup_reached(
            self._sources,
            _use_chain(decl, names),
            site,
            kind,
            owners_within=owners_within,
            keep_removed=keep_removed,
        )

    def _use_path_origins(
        self, site: ScopePath, decl: UseDecl, names: ScopePath
    ) -> frozenset[Origin]:
        """The scopes and types *names*, spelled beneath *decl*'s anchor in region *site*, name."""
        route = _use_route(decl, names)
        return spelled_origins(
            self._sources,
            _use_chain(decl, names) if route is None else route,
            site,
            anchored=decl.anchored,
        )

    def _names_qualifier(
        self, site: ScopePath, decl: UseDecl, names: ScopePath, owners_within: int | None = None
    ) -> bool:
        """Whether *names*, spelled beneath *decl*'s anchor in region *site*, names a qualifier.

        With *owners_within*, only a type its first that many names reach projects.
        """
        return bool(unremoved(self._use_path_origins(site, decl, names), self._sources)) or bool(
            self._use_path_reached(site, decl, names, LookupKind.TYPE, owners_within)
        )

    def _hidden(
        self, site: ScopePath, decl: UseDecl, names: ScopePath, owners_within: int | None = None
    ) -> HiddenMemberError | None:
        """*names*, spelled beneath *decl*'s anchor in region *site*, as hidden when removed.

        See :func:`lookup_hidden`, *owners_within* as there; ``None`` for a
        module route alone.
        """
        if _use_route(decl, names) is not None:
            return None
        return lookup_hidden(self._sources, _use_chain(decl, names), site, owners_within)

    def validate(self, site: ScopePath, decl: UseDecl) -> None:
        """Check that *decl*, written in region *site*, names a qualifier, each item a path beneath.

        A single-item rename's target is the declaration it renames. An item
        is a path declared beneath the target: a type the target reaches
        projects its member table, and an alias inside the item reads its
        target as written where the alias is declared. A target or item
        naming nothing visible is hidden when a ``hiding`` removed it or a
        prefix, else unknown.
        """
        target = _use_target(decl)
        with self._reading_use(decl):
            renames = self._use_renames(site, decl)
            if not renames and not self._names_qualifier(site, decl, target):
                raise self._hidden(site, decl, target) or UnknownQualifierError(
                    _use_target_spelling(decl),
                    span=decl.span,
                    repair=MissRepair.IMPORT_MODULE,
                    chain=_use_chain(decl, target),
                )
            if decl.alias is not None:
                reject_unreadable_binding_name(
                    decl.alias,
                    decl.span,
                    unreadable_value=lambda: (
                        renames and self._binds_unreadable_value(site, decl, target)
                    ),
                    is_qualifier=lambda: not renames,
                )
            for item in (*(decl.tail or ()), *decl.hidden):
                item_path = _item_path(item)
                path = (*target, *item_path)
                if not (
                    self._names_qualifier(site, decl, path, len(target))
                    or self._use_path_reached(site, decl, path, LookupKind.VALUE, len(target))
                    or self._pending_at(site, decl, path)
                ):
                    raise self._hidden(site, decl, path, len(target)) or UnknownMemberError(
                        _use_target_spelling(decl, item_path),
                        span=decl.span,
                        chain=_use_chain(decl, path),
                    )
            for item in decl.tail or ():
                item_path = _item_path(item)
                path = (*target, *item_path)
                bound = item.rename or (item_path[0] if len(item_path) == 1 else None)
                if bound is not None:
                    reject_unreadable_binding_name(
                        bound,
                        decl.span,
                        unreadable_value=lambda: self._binds_unreadable_value(
                            site, decl, path, len(target)
                        ),
                        is_qualifier=lambda: (
                            not self._names_declaration(site, decl, path, len(target))
                        ),
                    )
