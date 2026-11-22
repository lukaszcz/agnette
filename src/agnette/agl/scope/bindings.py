"""Which of a module's own static bindings and instances an expression reads.

One module's ``let``/``var`` roots and instances indexed by declaration, and the reverse
question answered over scope's resolution table rather than over spelling: a
reference reads a binding of this module exactly when ordinary name resolution
says it does. Constant classification and initializer ordering both ask it, so
they cannot disagree about which binding a name names.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from agnette.agl.modules.ids import ModuleId
from agnette.agl.scope.symbols import BindingRef, ModuleResolution
from agnette.agl.syntax.nodes import (
    Expr,
    InstanceDef,
    InstanceValueDef,
    Lambda,
    LetDecl,
    VarDecl,
    static_binding_node_id,
    static_instance_items,
    static_items,
)
from agnette.agl.syntax.visitor import node_id_of, walk
from agnette.util.graph import is_cycle, reachable_from, sccs

__all__ = ["ModuleBindingReferences"]

_NO_READS: Mapping[int, frozenset[int]] = {}
"""No occurrence evaluates an instance implicitly."""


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
        self._initialized: dict[int, LetDecl | VarDecl | InstanceDef | InstanceValueDef] = {
            **self.declarations,
            **self.instances,
        }
        self._source_order = {
            item.node_id: index
            for index, item in enumerate(static_items(resolved.program.body.items))
        }

    def reference(self, node_id: int) -> BindingRef | None:
        """Return what the reference *node_id* resolves to, in any module."""
        return self._resolved.resolution.get(node_id)

    def _declaration_id(self, node_id: int) -> int | None:
        """Return the declaration, of any module, that the reference *node_id* names."""
        reference = self.reference(node_id)
        return None if reference is None else reference.decl_node_id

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

    def dependencies(
        self, expr: Expr, implicit: Mapping[int, frozenset[int]] = _NO_READS
    ) -> frozenset[int]:
        """Return the bindings and instances of this module that evaluating *expr* reads."""
        return self._raw_dependencies(expr, implicit) & self._initialized.keys()

    def _raw_dependencies(
        self, expr: Expr, implicit: Mapping[int, frozenset[int]]
    ) -> frozenset[int]:
        """Return the declarations, of any module, that evaluating *expr* reads.

        A reference reads the declaration it names, and an occurrence the instances its
        evidence uses (*implicit*, by node id). A lambda's body is not evaluated with it, so
        it reads nothing.
        """
        occurrences: list[int] = []
        deferred: set[int] = set()

        def collect(node: object) -> None:
            if isinstance(node, Lambda):
                walk(node, collect_deferred)
            elif (node_id := node_id_of(node)) is not None:
                occurrences.append(node_id)

        def collect_deferred(node: object) -> None:
            if (node_id := node_id_of(node)) is not None:
                deferred.add(node_id)

        walk(expr, collect)
        reads: set[int] = set()
        for node_id in occurrences:
            if node_id in deferred:
                continue
            reads.update(implicit.get(node_id, ()))
            if (decl_node_id := self._declaration_id(node_id)) is not None:
                reads.add(decl_node_id)
        return frozenset(reads)

    def initialization_reads(
        self, expr: Expr, implicit: Mapping[int, frozenset[int]] = _NO_READS
    ) -> frozenset[int]:
        """Return the declarations of this module that must exist before *expr* is evaluated.

        What *expr* reads (:meth:`dependencies`) and, since reading an instance builds its
        value there, what each instance it reads reads (:meth:`instance_reads`), transitively.
        A module's initializer order and its cycle check are both defined over this relation.
        """
        return self._closure(self.dependencies(expr, implicit), implicit)

    def instance_reads(
        self, decl_node_id: int, implicit: Mapping[int, frozenset[int]] = _NO_READS
    ) -> frozenset[int]:
        """Return the declarations of this module that must exist before an instance is built.

        An instance value's reads are those of its expression. A block instance builds its
        value from member closures, which read nothing, and the supertrait evidence it
        resolved at its declaration.
        """
        return self._closure(self._instance_dependencies(decl_node_id, implicit), implicit)

    def _closure(
        self, reads: frozenset[int], implicit: Mapping[int, frozenset[int]]
    ) -> frozenset[int]:
        """Return *reads* with the instance reads of every instance among them, transitively."""
        return frozenset(
            reachable_from(
                reads,
                lambda decl_node_id: (
                    self._instance_dependencies(decl_node_id, implicit)
                    if decl_node_id in self.instances
                    else ()
                ),
            )
        )

    def _instance_dependencies(
        self, decl_node_id: int, implicit: Mapping[int, frozenset[int]]
    ) -> frozenset[int]:
        """Return what building the instance *decl_node_id* reads directly, in this module."""
        return self._raw_instance_dependencies(decl_node_id, implicit) & self._initialized.keys()

    def _raw_instance_dependencies(
        self, decl_node_id: int, implicit: Mapping[int, frozenset[int]]
    ) -> frozenset[int]:
        """Return what building the instance *decl_node_id* reads directly, in any module."""
        instance = self.instances[decl_node_id]
        if isinstance(instance, InstanceValueDef):
            return self._raw_dependencies(instance.value, implicit)
        return frozenset(implicit.get(decl_node_id, ()))

    def construction_closure(
        self, decl_node_ids: Iterable[int], implicit: Mapping[int, frozenset[int]]
    ) -> frozenset[int]:
        """Return the declarations that building the instances *decl_node_ids* reads, transitively.

        It holds the instances themselves, their supertrait evidence and directly called
        instance functions, the bindings and explicit evidence entries their values name, and
        any of those of other modules (not followed further). The evidence terms need not
        descend into explicit entries: the entry is an expression of the walked value.
        """
        return frozenset(
            reachable_from(
                decl_node_ids,
                lambda decl_node_id: (
                    self._raw_instance_dependencies(decl_node_id, implicit)
                    if decl_node_id in self.instances
                    else ()
                ),
            )
        )


def initialization_cycle(
    modules: Iterable[ModuleBindingReferences], implicit: Mapping[int, frozenset[int]]
) -> LetDecl | VarDecl | InstanceDef | InstanceValueDef | None:
    """Find an initialization cycle across the supplied modules."""
    modules = tuple(modules)
    initialized = {key: value for module in modules for key, value in module._initialized.items()}
    order = {
        node_id: (index, module._source_order[node_id])
        for index, module in enumerate(modules)
        for node_id in module._initialized
    }
    reads = {
        decl_node_id: (
            module._raw_instance_dependencies(decl_node_id, implicit)
            if decl_node_id in module.instances
            else module._raw_dependencies(module.declarations[decl_node_id].value, implicit)
        )
        & initialized.keys()
        for module in modules
        for decl_node_id in module._initialized
    }
    cyclic = [
        decl_node_id
        for component in sccs(reads, key=order.__getitem__)
        if is_cycle(component, reads)
        for decl_node_id in component
    ]
    return initialized[min(cyclic, key=order.__getitem__)] if cyclic else None
