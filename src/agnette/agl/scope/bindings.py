"""Which of a module's own static bindings and instances an expression reads.

One module's ``let``/``var`` roots and instances indexed by declaration, and the reverse
question answered over scope's resolution table rather than over spelling: a
reference reads a binding of this module exactly when ordinary name resolution
says it does. Constant classification and initializer ordering both ask it, so
they cannot disagree about which binding a name names.
"""

from __future__ import annotations

from agnette.agl.modules.ids import ModuleId
from agnette.agl.scope.symbols import BindingRef, ModuleResolution
from agnette.agl.syntax.nodes import (
    Expr,
    InstanceDef,
    InstanceValueDef,
    Lambda,
    LetDecl,
    VarDecl,
    VarRef,
    static_binding_node_id,
    static_instance_items,
    static_items,
)
from agnette.agl.syntax.visitor import walk
from agnette.util.graph import sccs

__all__ = ["ModuleBindingReferences"]


class ModuleBindingReferences:
    """One module's static ``let``/``var`` bindings and instances, and who reads them."""

    def __init__(self, resolved: ModuleResolution, module_id: ModuleId) -> None:
        self._resolved = resolved
        self._module_id = module_id
        self.declarations: dict[int, LetDecl | VarDecl] = {
            static_binding_node_id(item): item
            for item in static_items(resolved.program.body.items)
            if isinstance(item, (LetDecl, VarDecl))
        }
        self.instances: dict[int, InstanceDef | InstanceValueDef] = {
            item.node_id: item for item in static_instance_items(resolved.program.body.items)
        }
        self._source_order = {
            item.node_id: index
            for index, item in enumerate(static_items(resolved.program.body.items))
        }

    def reference(self, node_id: int) -> BindingRef | None:
        """Return what the reference *node_id* resolves to, in any module."""
        return self._resolved.resolution.get(node_id)

    def _own_declaration_id(self, node_id: int) -> int | None:
        """Return the declaration of this module that the reference *node_id* names."""
        reference = self.reference(node_id)
        if reference is None or reference.module_id != self._module_id:
            return None
        return reference.decl_node_id

    def declaration_for(self, node_id: int) -> LetDecl | VarDecl | None:
        """Return the static binding of this module the reference *node_id* names."""
        decl_node_id = self._own_declaration_id(node_id)
        return None if decl_node_id is None else self.declarations.get(decl_node_id)

    def dependencies(self, expr: Expr) -> frozenset[int]:
        """Return the bindings and instances of this module that evaluating *expr* reads.

        A lambda's body is not evaluated with it, so it reads nothing.
        """
        references: list[VarRef] = []
        deferred: set[int] = set()

        def collect(node: object) -> None:
            if isinstance(node, VarRef):
                references.append(node)
            elif isinstance(node, Lambda):
                walk(node, collect_deferred)

        def collect_deferred(node: object) -> None:
            if isinstance(node, VarRef):
                deferred.add(node.node_id)

        walk(expr, collect)
        reads = {
            decl_node_id
            for node in references
            if node.node_id not in deferred
            and (decl_node_id := self._own_declaration_id(node.node_id)) is not None
        }
        return frozenset(
            decl_node_id
            for decl_node_id in reads
            if decl_node_id in self.declarations or decl_node_id in self.instances
        )

    def initialization_reads(self, expr: Expr) -> frozenset[int]:
        """Return the declarations of this module that must exist before *expr* is evaluated.

        What *expr* reads (:meth:`dependencies`) and, since reading an instance builds its
        value there, what each instance value it reads reads, transitively. A module's
        initializer order and its cycle check are both defined over this relation.
        """
        reads: set[int] = set()
        pending = [expr]
        while pending:
            for decl_node_id in self.dependencies(pending.pop()):
                if decl_node_id in reads:
                    continue
                reads.add(decl_node_id)
                instance = self.instances.get(decl_node_id)
                if isinstance(instance, InstanceValueDef):
                    pending.append(instance.value)
        return frozenset(reads)

    def initialization_cycle(self) -> LetDecl | VarDecl | InstanceValueDef | None:
        """Return the first declaration, in source order, on a cycle of initialization reads."""
        initialized: dict[int, LetDecl | VarDecl | InstanceValueDef] = {
            **self.declarations,
            **{
                decl_node_id: item
                for decl_node_id, item in self.instances.items()
                if isinstance(item, InstanceValueDef)
            },
        }
        reads = {
            decl_node_id: self.initialization_reads(item.value)
            for decl_node_id, item in initialized.items()
        }
        cyclic = [
            decl_node_id
            for component in sccs(reads, key=self._source_order.__getitem__)
            if len(component) > 1 or component[0] in reads.get(component[0], ())
            for decl_node_id in component
        ]
        return initialized[min(cyclic, key=self._source_order.__getitem__)] if cyclic else None
