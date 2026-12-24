"""Direct references from declarations, static initializers and field defaults.

Edges come from checked bindings, method selections, instance evidence and
constructor omissions. :mod:`agnette.agl.typecheck.reachability` walks them.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import NamedTuple

from agnette.agl.ir.static_keys import StaticBindingKey, static_binding_key
from agnette.agl.modules.ids import ModuleId
from agnette.agl.scope.bindings import ModuleBindingReferences
from agnette.agl.scope.instance_keys import declaration_name
from agnette.agl.scope.symbols import BinderKind, BindingRef, DeclarationKey
from agnette.agl.semantics.evidence import EvidenceTerm, instance_decls
from agnette.agl.semantics.types import ExceptionType, RecordType
from agnette.agl.syntax.nodes import (
    AssignStmt,
    Call,
    EnumDef,
    ExceptionDef,
    FieldAccess,
    FuncDef,
    InstanceDef,
    InstanceValueDef,
    RecordDef,
    VariantDef,
    VarRef,
    scope_names,
    static_function_items,
    static_instance_items,
    static_trait_items,
    static_type_items,
)
from agnette.agl.syntax.visitor import SyntaxNode, node_id_of, walk
from agnette.agl.typecheck.env import CheckedModule

_STATIC_BINDING_KINDS = frozenset({BinderKind.let_binding, BinderKind.var_binding})
_CALLABLE_KINDS = frozenset({BinderKind.function_binding, BinderKind.instance_binding})


type FieldDefaultKey = tuple[ModuleId, int, str]  # module, nominal declaration id, field name


@dataclass(frozen=True, slots=True)
class References:
    """The direct references of one summary root.

    ``functions``
        Functions, methods, named instances and ``builtin`` declarations included.
    ``params``
        Static ``@param`` bindings.
    ``bindings``
        Other static ``let``/``var`` bindings.
    ``field_defaults``
        Defaults used by constructor occurrences.
    """

    functions: frozenset[DeclarationKey] = frozenset()
    params: frozenset[StaticBindingKey] = frozenset()
    bindings: frozenset[StaticBindingKey] = frozenset()
    field_defaults: frozenset[FieldDefaultKey] = frozenset()


class ReferenceSummaries(NamedTuple):
    """A module's callable, static binding and field default summaries."""

    declarations: dict[DeclarationKey, References]
    bindings: dict[StaticBindingKey, References]
    field_defaults: dict[FieldDefaultKey, References]


class _Collector:
    def __init__(self, checked: CheckedModule) -> None:
        self._checked = checked
        self._type_table = checked.type_env.type_table
        self.static_bindings = ModuleBindingReferences(
            checked.resolved, checked.module_id
        ).declarations

    def collect(self, *roots: SyntaxNode, host: Iterable[int] = ()) -> References:
        """Collect the references made anywhere inside *roots*.

        *host* lists the host parameters the root declares, by node id: reading them uses
        the instances of their evidence.
        """
        functions: set[DeclarationKey] = set()
        params: set[StaticBindingKey] = set()
        bindings: set[StaticBindingKey] = set()
        field_defaults: set[FieldDefaultKey] = set()

        def visit(node: object) -> None:
            if isinstance(node, (VarRef, AssignStmt)):
                ref = self._checked.binding_for(node.node_id)
                if ref is not None:
                    key = (ref.module_id, ref.scope_path, ref.name)
                    if ref.kind in _CALLABLE_KINDS:
                        functions.add(key)
                    elif ref.kind in _STATIC_BINDING_KINDS and self._is_static(ref):
                        (params if ref.is_param else bindings).add(key)
            elif isinstance(node, FieldAccess):
                method = self._checked.method_selection_for(node.node_id)
                if method is not None:
                    functions.add(method.declaration_key)
            node_id = node_id_of(node)
            if node_id is not None:
                functions.update(self._instances(self._checked.evidence.get(node_id, ())))
            if isinstance(node, (Call, VarRef)):
                field_defaults.update(self._used_field_defaults(node))

        for root in roots:
            walk(root, visit)
        for node_id in host:
            if (terms := self._checked.host_evidence.get(node_id)) is not None:
                functions.update(self._instances(entry.evidence for entry in terms.entries()))
        return References(
            frozenset(functions), frozenset(params), frozenset(bindings), frozenset(field_defaults)
        )

    def _instances(self, terms: Iterable[EvidenceTerm]) -> Iterator[DeclarationKey]:
        """The declarations of the instances that *terms* use."""
        for decl_node_id in instance_decls(terms):
            instance = self._type_table.instance_declared_at(decl_node_id)
            assert instance is not None
            yield instance.declaration_key

    def _used_field_defaults(self, node: Call | VarRef) -> Iterator[FieldDefaultKey]:
        """Find the defining field of each omitted slot, including inherited fields."""
        node_id = node.node_id
        checked = self._checked
        if isinstance(node, Call):
            signature = checked.constructor_signatures.get(node_id)
            if signature is None or not isinstance(
                owner := signature.result_template, (RecordType, ExceptionType)
            ):
                return
            supplied = checked.argument_bindings.constructor_calls.get(node_id)
            if supplied is None:
                slots = checked.partial_calls[node_id].arguments
                omitted = {
                    name
                    for name, slot in zip(signature.field_names, slots, strict=True)
                    if slot is None
                }
            else:
                omitted = set(signature.field_names) - supplied.keys()
        else:
            typ = checked.node_types.get(node_id)
            if not isinstance(typ, RecordType) or checked.constructor_ref_for(node_id) is None:
                return
            owner = typ
            omitted = set(self._type_table.record_fields(owner))
        if not omitted:
            return
        if isinstance(owner, ExceptionType):
            definitions = self._type_table.exception_field_defs(owner.decl_id)
        else:
            definition = self._type_table.get_by_id(owner.decl_id)
            assert definition is not None
            definitions = (definition,)
        for definition in reversed(definitions):
            for name, _ in definition.fields:
                if name in omitted:
                    omitted.remove(name)
                    yield (definition.module_id, definition.decl_node_id, name)

    def _is_static(self, ref: BindingRef) -> bool:
        """Whether a ``let``/``var`` reference names a module-level binding, not a local."""
        return ref.module_id != self._checked.module_id or ref.decl_node_id in self.static_bindings


def compute_references(checked: CheckedModule) -> ReferenceSummaries:
    """Summarize the roots of the reachability graph in one checked module."""
    collector = _Collector(checked)
    module_id = checked.module_id
    items = checked.resolved.program.body.items
    declarations: dict[DeclarationKey, References] = {}
    for funcdef in static_function_items(items):
        key = (module_id, scope_names(funcdef.scope_path), funcdef.name)
        declarations[key] = collector.collect(
            *_function_roots(funcdef), host=[param.node_id for param in funcdef.params]
        )
    # A trait member's dispatcher runs the member's parameter defaults.
    for trait in static_trait_items(items):
        for member in trait.members:
            key = (module_id, trait.member_scope_path, member.name)
            declarations[key] = collector.collect(*_function_roots(member))
    # An instance is a declaration like a function: using it reaches what its value or member
    # bodies reference, and the instances its supertrait evidence resolves.
    for instance in static_instance_items(items):
        key = (module_id, scope_names(instance.scope_path), declaration_name(instance))
        declarations[key] = collector.collect(*_instance_roots(instance))
    bindings = {
        static_binding_key(module_id, scope_names(item.scope_path), item.name): collector.collect(
            item.value, host=(item.node_id,)
        )
        for item in collector.static_bindings.values()
    }
    field_defaults = {
        (module_id, nominal.node_id, field.name): collector.collect(field.default)
        for item in static_type_items(items)
        for nominal in (item.members if isinstance(item, EnumDef) else (item,))
        if isinstance(nominal, (RecordDef, ExceptionDef, VariantDef))
        for field in nominal.fields
        if field.default is not None
    }
    return ReferenceSummaries(declarations, bindings, field_defaults)


def _function_roots(funcdef: FuncDef) -> list[SyntaxNode]:
    """The expressions that run when *funcdef* does: parameter defaults and body."""
    roots: list[SyntaxNode] = [
        param.default for param in funcdef.params if param.default is not None
    ]
    if funcdef.body is not None:
        roots.append(funcdef.body)
    return roots


def _instance_roots(instance: InstanceDef | InstanceValueDef) -> list[SyntaxNode]:
    """The nodes that run when *instance* is used: its value, or the block with its members."""
    return [instance.value if isinstance(instance, InstanceValueDef) else instance]
