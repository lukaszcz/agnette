"""Go-to-definition: map a source position to the declarations its name denotes.

Reads only pipeline results: scope resolution for names, and type checking, when it
succeeded, for type-directed selections (fields, methods, bare patterns, named arguments).

Type names without a scope selection can refer to lexical type parameters, including
those bound in a builtin receiver head (``array[E]``). The implicit ``Self`` of a derived
method goes to the first parameter of its trait, not to the trait itself. The
scope segments written before a function name go to the scopes and owner they spell, paired
with the declared path from its end, so an alias goes to the element it replaces. A named
argument goes to the parameter, field or trait member it binds. For a constructor alias,
the checked signature identifies the constructed type; for a record update, the checked
type identifies the record being copied.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path

from agnette.agl.highlight.categories import Category
from agnette.agl.highlight.lexical import lexical_spans
from agnette.agl.highlight.semantic import NameOccurrence, SpannedNode, name_occurrences
from agnette.agl.modules.ids import ModuleId
from agnette.agl.scope.program import ResolvedProgram
from agnette.agl.scope.symbols import (
    BinderKind,
    BindingRef,
    ConstructorRef,
    DeclarationKey,
    DeclarationSelection,
    ModuleResolution,
    OwnerMemberSelection,
    ReceiverOwner,
    ScopePath,
    TypeSelection,
    qname_declaration,
)
from agnette.agl.scope.type_names import selection_node_id
from agnette.agl.semantics.types import ExceptionType, RecordType
from agnette.agl.syntax.nodes import (
    AsPattern,
    AssignStmt,
    BuiltinVarDecl,
    Call,
    CatchClause,
    Constraint,
    ConstructorPattern,
    EnumDef,
    ExceptionDef,
    ExportDecl,
    ExportItem,
    Expr,
    FieldAccess,
    FieldTarget,
    FuncDef,
    ImportDecl,
    ImportItem,
    InfixDecl,
    InstanceDef,
    InstanceValueDef,
    IsTest,
    LetDecl,
    Loop,
    NamedArg,
    Param,
    QualifierChain,
    RecordDef,
    RecordUpdate,
    ScopedDeclaration,
    ScopeRegion,
    ScopeSegment,
    TraitDef,
    TypeAlias,
    UseDecl,
    VarDecl,
    VariantDef,
    VariantRef,
    VarPattern,
    VarRef,
    scope_names,
)
from agnette.agl.syntax.types import SELF_TYPE_PARAM, AppliedT, NameT
from agnette.agl.syntax.visitor import plain_type_names, walk
from agnette.agl.typecheck.env import CheckedModule
from agnette.agl.typecheck.program import CheckedProgram
from agnette.util.text import normalize_newlines

__all__ = ["Location", "definitions", "source_offset"]

_DECLARATIONS = (
    FuncDef,
    RecordDef,
    EnumDef,
    ExceptionDef,
    TraitDef,
    InstanceDef,
    InstanceValueDef,
    TypeAlias,
    LetDecl,
    VarDecl,
    BuiltinVarDecl,
    VariantDef,
    Param,
    AsPattern,
    Loop,
    ScopeRegion,
    Constraint,
)
_SCOPED = (
    FuncDef,
    RecordDef,
    EnumDef,
    ExceptionDef,
    TraitDef,
    InstanceDef,
    InstanceValueDef,
    TypeAlias,
    LetDecl,
    VarDecl,
)
_VALUE_NAMES = (VarRef, ConstructorPattern, NameT, AppliedT, IsTest, VarPattern)


@dataclass(frozen=True, slots=True)
class Location:
    """A 1-based *line* and character *column* in *path*, with that line's *text*."""

    path: Path
    line: int
    column: int
    text: str


@dataclass(frozen=True, slots=True)
class _Target:
    """A declared *name* on *node_id* in *module_id*, possibly a type parameter."""

    module_id: ModuleId
    node_id: int
    name: str
    type_parameter: bool = False


@dataclass(frozen=True, slots=True)
class _ScopeSegment:
    """Segment *position* of the scope path *written* before a function name.

    The function is declared at *path* in *module_id*; a method's *path* ends with its owner.
    """

    module_id: ModuleId
    path: ScopePath
    written: tuple[str, ...]
    position: int


def source_offset(text: str, line: int, column: int) -> int | None:
    """Return the offset of 1-based *line* and *column* in *text*, or ``None`` past its end."""
    lines = text.split("\n")
    if not (1 <= line <= len(lines) and 1 <= column <= len(lines[line - 1]) + 1):
        return None
    return sum(len(previous) + 1 for previous in lines[: line - 1]) + column - 1


class _ModuleIndex:
    """One module's text, name occurrences, and the syntax facts navigation looks up by node id.

    That is the nodes themselves, qualifier chains, module paths, section headers, instance
    members, scope segments written before function names, type names bound to type
    parameters or to a derived method's owner (``Self``), and the owners of named arguments.
    """

    def __init__(self, program: ResolvedProgram, module_id: ModuleId, text: str) -> None:
        self.text = text
        self.spans = lexical_spans(text)
        self.occurrences = name_occurrences(text, self.spans, program, module_id)
        self.starts = [occurrence.start for occurrence in self.occurrences]
        # First start of each spelling within a node, separating its name from its parameters.
        self.named = {
            _Target(module_id, o.node.node_id, o.name, o.type_parameter): o.start
            for o in reversed(self.occurrences)
        }
        self.nodes: dict[int, SpannedNode] = {}
        self.chains: list[QualifierChain] = []
        self.module_paths: list[ImportDecl | ExportDecl] = []
        self.headers: set[int] = set()
        self.instance_members: dict[int, InstanceDef] = {}
        # Scope segments written before function names, by node id.
        self.scope_segments: dict[int, _ScopeSegment] = {}
        # Declared scope paths of this module's functions, by node id.
        self.function_paths = {
            ref.decl_node_id: key[1]
            for key, ref in program.modules[module_id].resolved.declarations.items()
            if key[0] == module_id and ref.kind is BinderKind.function_binding
        }
        # Type names by node id: the parameter binder or the owner supplying derived `Self`.
        self.type_variables: dict[int, _Target] = {}
        self.self_owners: dict[int, ReceiverOwner] = {}
        # Calls and record updates by the node ids of their named arguments.
        self.argument_owners: dict[int, Call | RecordUpdate] = {}
        self.module_id = module_id
        self.resolved = program.modules[module_id].resolved
        walk(self.resolved.program, self._collect)

    def _collect_function(self, function: FuncDef, owner: ReceiverOwner | None) -> None:
        """Index the scope segments written before *function*'s name; *owner* is its receiver's."""
        if owner is None:
            module_id, path = self.module_id, self.function_paths[function.node_id]
        elif owner.builtin is None:
            module_id, path = owner.module_id, owner.scope_path
        else:
            return
        written = scope_names(function.scope_path)
        self.scope_segments.update(
            (segment.node_id, _ScopeSegment(module_id, path, written, position))
            for position, segment in enumerate(function.scope_path)
        )

    def _bind_type_names(self, declaration: ScopedDeclaration, owner: ReceiverOwner | None) -> None:
        """Bind the type names in *declaration* to the parameters it declares.

        The ``Self`` of a derived method, whose receiver is *owner*, is bound to that trait. A
        nested declaration binds after its enclosing one, so the nearest binder wins.
        """
        trait_owner = owner if owner is not None and owner.trait else None
        if not (declaration.type_params or trait_owner):
            return
        candidates = {
            name: _Target(self.module_id, declaration.node_id, name, type_parameter=True)
            for name in declaration.own_type_params
        }
        head = declaration.receiver_type if isinstance(declaration, FuncDef) else None
        if head is not None:
            # A builtin receiver binds the parameters its head spells, first spelling first.
            for name in reversed(plain_type_names(head)):
                if name.name in declaration.type_params:
                    candidates[name.name] = _Target(self.module_id, name.node_id, name.name)
        # Only parameters with a located binding occurrence are navigable.
        binders = {name: binder for name, binder in candidates.items() if binder in self.named}
        roots = (declaration,) if head is None else (declaration, head)
        for name in plain_type_names(*roots):
            if name.node_id in self.resolved.owner_declarations:
                continue  # Scope selects trait heads even when a parameter has the same name.
            if name.name in binders:
                self.type_variables[name.node_id] = binders[name.name]
            elif trait_owner is not None and name.name == SELF_TYPE_PARAM:
                self.self_owners[name.node_id] = trait_owner

    def _collect(self, node: object) -> None:
        if isinstance(node, ScopedDeclaration):
            owner = None
            if isinstance(node, FuncDef):
                owner = self.resolved.receiver_owner_for(self.module_id, node)
                if node.scope_path:
                    self._collect_function(node, owner)
                if node.receiver_type is not None:
                    walk(node.receiver_type, self._collect)
            self._bind_type_names(node, owner)
        if isinstance(node, Call):
            self.argument_owners.update((argument.node_id, node) for argument in node.named_args)
        if isinstance(node, RecordUpdate):
            self.argument_owners.update((update.node_id, node) for update in node.updates)
        if isinstance(node, SpannedNode):
            self.nodes[node.node_id] = node
        if isinstance(node, QualifierChain):
            self.chains.append(node)
        if isinstance(node, (ImportDecl, ExportDecl)):
            self.module_paths.append(node)
        if isinstance(node, ScopeRegion):
            self.headers.add(node.segment.node_id)
        if isinstance(node, InstanceDef):
            self.instance_members.update((member.node_id, node) for member in node.members)

    def occurrence_at(self, offset: int) -> NameOccurrence | None:
        """Return the name containing *offset*, else the one ending there."""
        index = bisect_right(self.starts, offset) - 1
        if index < 0:
            return None
        occurrence = self.occurrences[index]
        return occurrence if offset <= occurrence.end else None

    def category_at(self, offset: int) -> Category | None:
        for start, end, category in self.spans:
            if start <= offset < end:
                return category
        return None

    def location(self, path: Path, offset: int) -> Location:
        line_start = self.text.rfind("\n", 0, offset) + 1
        line_end = self.text.find("\n", offset)
        return Location(
            path,
            self.text.count("\n", 0, offset) + 1,
            offset - line_start + 1,
            self.text[line_start : len(self.text) if line_end < 0 else line_end],
        )


class _Navigator:
    def __init__(
        self, program: ResolvedProgram, checked: CheckedProgram | None, source: str
    ) -> None:
        self.program = program
        self.checked = checked
        self.indices = {program.entry_id: _ModuleIndex(program, program.entry_id, source)}

    def index(self, module_id: ModuleId) -> _ModuleIndex:
        if module_id not in self.indices:
            text = normalize_newlines(self.program.modules[module_id].source_text)
            self.indices[module_id] = _ModuleIndex(self.program, module_id, text)
        return self.indices[module_id]

    def path(self, module_id: ModuleId) -> Path | None:
        return self.resolution(module_id).origin_path

    def node(self, target: _Target) -> SpannedNode:
        return self.index(target.module_id).nodes[target.node_id]

    def resolution(self, module_id: ModuleId) -> ModuleResolution:
        return self.program.modules[module_id].resolved

    def checked_module(self, module_id: ModuleId) -> CheckedModule | None:
        return None if self.checked is None else self.checked.modules.get(module_id)

    # -- locations -------------------------------------------------------

    def locate(self, target: _Target | ModuleId) -> Location | None:
        """Locate a declaration's name, or a module's start."""
        module_id = target if isinstance(target, ModuleId) else target.module_id
        path = self.path(module_id)
        if path is None:
            return None
        index = self.index(module_id)
        if isinstance(target, ModuleId):
            return index.location(path, 0)
        node = self.node(target)
        if isinstance(node, ScopeRegion):
            node = node.segment
        # An implicitly declared scope's node is the first declaration spelling it.
        prefixes = node.scope_path if isinstance(node, _SCOPED) else ()
        start = next(
            index.named[key]
            for candidate in (node, *prefixes)
            if (key := replace(target, node_id=candidate.node_id)) in index.named
        )
        return index.location(path, start)

    # -- targets ---------------------------------------------------------

    def binding(self, ref: BindingRef) -> _Target:
        return _Target(ref.module_id, ref.decl_node_id, ref.name)

    def constructor(self, ref: ConstructorRef) -> _Target:
        return _Target(ref.owner_module_id, ref.owner_decl_node_id, ref.owner_name)

    def key(self, key: DeclarationKey) -> _Target:
        """The declaration or scope *key* names; types are declarations."""
        module_id, path, name = key
        resolved = self.resolution(module_id)
        if key in resolved.declarations:
            return self.binding(resolved.declarations[key])
        return _Target(module_id, resolved.scope_nodes[(*path, name)].node_id, name)

    def selection(self, selection: TypeSelection | None) -> Iterator[_Target]:
        if isinstance(selection, DeclarationSelection):
            yield self.key(selection.key)
        elif isinstance(selection, OwnerMemberSelection):
            owner = self.key(selection.owner)
            enum = self.node(owner)
            members = enum.members if isinstance(enum, EnumDef) else ()
            for member in members:
                if isinstance(member, VariantDef) and member.name == selection.member:
                    yield _Target(owner.module_id, member.node_id, member.name)

    def references(self, resolved: ModuleResolution, node_id: int, name: str) -> Iterator[_Target]:
        for qname in sorted(resolved.name_references.get((node_id, name), ()), key=str):
            yield self.key(qname_declaration(qname))

    def reference(
        self, module_id: ModuleId, node: SpannedNode
    ) -> BindingRef | ConstructorRef | None:
        """The binding or constructor a value or pattern *node* refers to."""
        checked = self.checked_module(module_id)
        node_id = node.node_id
        if checked is None:
            resolved = self.resolution(module_id)
            return resolved.resolution.get(node_id) or resolved.constructor_refs.get(node_id)
        return (
            checked.pattern_binding_refs.get(node_id)
            or checked.binding_for(node_id)
            or checked.pattern_constructor_refs.get(node_id)
            or checked.constructor_ref_for(node_id)
            or checked.pattern_classifications.get(node_id)
        )

    def value(self, module_id: ModuleId, node: SpannedNode) -> Iterator[_Target]:
        """Targets of a value, pattern, or type name node."""
        resolved = self.resolution(module_id)
        reference = self.reference(module_id, node)
        if isinstance(reference, BindingRef):
            yield self.binding(reference)
        elif isinstance(reference, ConstructorRef):
            yield self.constructor(reference)
        elif isinstance(node, (NameT, AppliedT)):
            yield from self.type_name(module_id, node)
        elif isinstance(node, VarPattern) and (
            self.checked_module(module_id) is not None
            or not resolved.pattern_constructor_candidates.get(node.node_id)
        ):
            yield _Target(module_id, node.node_id, node.name)

    def type_name(self, module_id: ModuleId, node: NameT | AppliedT) -> Iterator[_Target]:
        """Targets of a type name: its lexical parameter or the scope selection."""
        index = self.index(module_id)
        if node.node_id in index.type_variables:
            yield index.type_variables[node.node_id]
        elif node.node_id in index.self_owners:
            owner = index.self_owners[node.node_id]
            trait = self.key(owner.key)
            declaration = self.node(trait)
            assert isinstance(declaration, TraitDef)
            yield _Target(
                trait.module_id, trait.node_id, declaration.type_params[0], type_parameter=True
            )
        else:
            selection = self.resolution(module_id).owner_declarations.get(selection_node_id(node))
            yield from self.selection(selection)

    def member(self, module_id: ModuleId, node: FieldAccess | FieldTarget) -> Iterator[_Target]:
        checked = self.checked_module(module_id)
        if checked is None:
            return
        method = checked.method_selections.get(node.node_id)
        if method is not None:
            yield _Target(method.module_id, method.decl_node_id, method.name)
            return
        yield from self.field_of(module_id, node.obj, node.field)

    def field_of(self, module_id: ModuleId, expr: Expr, name: str) -> Iterator[_Target]:
        """Field *name* of the record or exception type checking gave *expr*."""
        checked = self.checked_module(module_id)
        if checked is None:
            return
        owner = checked.node_types[expr.node_id]
        assert isinstance(owner, (RecordType, ExceptionType)), "only nominal types have fields"
        yield from self.field(_Target(owner.module_id, owner.decl_id, owner.name), name)

    def field(self, owner: _Target, name: str) -> Iterator[_Target]:
        """Field *name* of a record or exception, else of an exception's base."""
        declaration = self.node(owner)
        assert isinstance(declaration, (RecordDef, VariantDef, ExceptionDef))
        for field in declaration.fields:
            if field.name == name:
                yield _Target(owner.module_id, field.node_id, name)
                return
        base = self.resolution(owner.module_id).owner_declarations.get(declaration.node_id)
        for selected in self.selection(base):
            yield from self.field(selected, name)

    def implemented(
        self, module_id: ModuleId, instance: InstanceDef, name: str
    ) -> Iterator[_Target]:
        """The trait member *name* an instance member implements."""
        checked = self.checked_module(module_id)
        if checked is not None:
            table = checked.type_env.type_table
            registered = table.instance_declared_at(instance.node_id)
            assert registered is not None
            owner_module, _path, trait_name = table.trait_source_key(registered.head.decl_id)
            decl_id = table.trait_source_id(registered.head.decl_id)
            yield from self.trait_member(_Target(owner_module, decl_id, trait_name), name)
            return

        # Without type checking, follow the nominal alias targets scope already resolved.
        selection = self.resolution(module_id).owner_declarations.get(
            selection_node_id(instance.head)
        )
        if not isinstance(selection, DeclarationSelection):
            return
        key = selection.key
        while True:
            owner_module, path, owner_name = key
            owner = self.resolution(owner_module).type_owners.get((*path, owner_name))
            if owner is None:
                return
            if owner.is_trait:
                yield from self.trait_member(self.key(key), name)
                return
            if owner.target is None:
                return
            key = qname_declaration(owner.target.qname)

    def trait_member(self, trait: _Target, name: str) -> Iterator[_Target]:
        declaration = self.node(trait)
        assert isinstance(declaration, TraitDef)
        yield from (
            _Target(trait.module_id, member.node_id, name)
            for member in declaration.members
            if member.name == name
        )

    def argument(
        self, module_id: ModuleId, owner: Call | RecordUpdate, name: str
    ) -> Iterator[_Target]:
        """The parameter, field or trait member the named argument *name* of *owner* binds."""
        if isinstance(owner, RecordUpdate):
            yield from self.field_of(module_id, owner.target, name)
            return
        callee = owner.callee
        if isinstance(callee, VarRef):
            callees = self.value(module_id, callee)
        elif isinstance(callee, FieldAccess):
            callees = self.member(module_id, callee)
        else:
            return
        for target in callees:
            declaration = self.node(target)
            if isinstance(declaration, TypeAlias):
                checked = self.checked_module(module_id)
                if checked is None:
                    continue
                nominal = checked.constructor_signatures[owner.node_id].result_template
                table = checked.type_env.type_table
                if nominal.decl_id in table.traits_by_id():
                    source_module, _path, source_name = table.trait_source_key(nominal.decl_id)
                    target = _Target(
                        source_module, table.trait_source_id(nominal.decl_id), source_name
                    )
                else:
                    target = _Target(nominal.module_id, nominal.decl_id, nominal.name)
                declaration = self.node(target)
            if isinstance(declaration, FuncDef):
                yield from (
                    _Target(target.module_id, param.node_id, name)
                    for param in declaration.params
                    if param.name == name
                )
            elif isinstance(declaration, TraitDef):
                yield from self.trait_member(target, name)
            elif isinstance(declaration, (RecordDef, VariantDef, ExceptionDef)):
                yield from self.field(target, name)

    def occurrence(
        self, module_id: ModuleId, occurrence: NameOccurrence
    ) -> Iterator[_Target | ModuleId]:
        node, name = occurrence.node, occurrence.name
        resolved = self.resolution(module_id)
        index = self.index(module_id)
        if occurrence.type_parameter:
            yield _Target(module_id, node.node_id, name, type_parameter=True)
        elif isinstance(node, ExceptionDef) and name == node.base:
            yield from self.selection(resolved.owner_declarations.get(node.node_id))
        elif isinstance(node, CatchClause):
            if name == node.binding:
                yield _Target(module_id, node.node_id, name)
            else:
                yield from self.selection(resolved.owner_declarations.get(node.node_id))
        elif isinstance(node, FuncDef) and node.node_id in index.instance_members:
            yield from self.implemented(module_id, index.instance_members[node.node_id], name)
        elif isinstance(node, _DECLARATIONS):
            yield _Target(module_id, node.node_id, name)
        elif isinstance(node, NamedArg) and node.node_id in index.argument_owners:
            yield from self.argument(module_id, index.argument_owners[node.node_id], name)
        elif isinstance(node, (FieldAccess, FieldTarget)):
            yield from self.member(module_id, node)
        elif isinstance(node, AssignStmt):
            yield self.binding(resolved.resolution[node.node_id])
        elif isinstance(node, (ImportItem, ExportItem)):
            yield from self.references(resolved, node.node_id, node.name)
        elif isinstance(node, UseDecl):
            yield from self.references(resolved, node.node_id, node.target[-1].name)
        elif isinstance(node, ScopeSegment) and node.node_id in index.headers:
            yield _Target(module_id, node.node_id, name)
        elif isinstance(node, ScopeSegment) and node.node_id in index.scope_segments:
            segment = index.scope_segments[node.node_id]
            yield from self.aligned(
                segment.module_id, segment.path, segment.written, segment.position
            )
        elif isinstance(node, (ScopeSegment, InfixDecl)):
            yield from self.references(resolved, node.node_id, name)
        elif isinstance(node, VariantRef):
            yield from self.selection(resolved.owner_declarations.get(node.chain.node_id))
        elif isinstance(node, _VALUE_NAMES):
            yield from self.value(module_id, node)

    def qualifier(
        self, module_id: ModuleId, chain: QualifierChain, segment: int
    ) -> Iterator[_Target | ModuleId]:
        """Targets of qualifier *segment*, aligned with the path its whole *chain* selects."""
        selection = self.resolution(module_id).owner_declarations[chain.node_id]
        if isinstance(selection, OwnerMemberSelection):
            target_module, owner_path, owner = selection.owner
            path = (*owner_path, owner)
        else:
            target_module, path, _ = selection.key
        yield from self.aligned(target_module, path, tuple(s.name for s in chain.segments), segment)

    def aligned(
        self, target_module: ModuleId, path: ScopePath, names: tuple[str, ...], segment: int
    ) -> Iterator[_Target | ModuleId]:
        """Targets of written segment *segment* of *names*, paired with the declared *path*.

        Scope resolution has validated the spelling, so the segments pair from the end: each
        goes to the element of *path* it spells or, as an alias, replaces, and the leading
        segments beyond *path* spell the module.
        """
        depth = len(path) - len(names) + segment
        if depth < 0:
            yield target_module
        else:
            yield self.key((target_module, path[:depth], path[depth]))

    def modules(self, declaration: ImportDecl | ExportDecl) -> list[ModuleId]:
        path = declaration.module_path
        graph = self.program.graph
        if declaration.wildcard:
            return sorted(graph.wildcard_targets[path], key=str)
        return [module_id for module_id in graph.modules if module_id.segments == path]

    def at(self, offset: int) -> Iterator[_Target | ModuleId]:
        entry = self.program.entry_id
        index = self.indices[entry]
        for chain in index.chains:
            for position, segment in enumerate(chain.segments):
                start = segment.span.start_offset
                if start <= offset <= start + len(segment.name):
                    yield from self.qualifier(entry, chain, position)
                    return
        occurrence = index.occurrence_at(offset)
        if occurrence is not None:
            if isinstance(occurrence.node, ImportDecl) and occurrence.name == occurrence.node.alias:
                yield from self.modules(occurrence.node)
            else:
                yield from self.occurrence(entry, occurrence)
            return
        if index.category_at(offset) is Category.MODULE:
            for declaration in index.module_paths:
                if declaration.span.start_offset <= offset < declaration.span.end_offset:
                    yield from self.modules(declaration)


def definitions(
    program: ResolvedProgram, checked: CheckedProgram | None, source: str, offset: int
) -> list[Location]:
    """Return the declarations the entry name at *offset* denotes, in a stable order.

    *source* is the entry's normalized text and *offset* a character offset into it.
    *checked* is ``None`` when type checking failed: type-directed names then resolve
    only where scope alone decides them.
    """
    navigator = _Navigator(program, checked, source)
    locations: list[Location] = []
    for target in navigator.at(offset):
        location = navigator.locate(target)
        if location is not None:
            locations.append(location)
    return locations
