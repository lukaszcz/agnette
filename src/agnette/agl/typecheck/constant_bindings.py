"""Which of a module's static bindings a constant expression may name.

A constant expression may name a constant of its own module, so deciding
whether one reference is constant means deciding whether the binding behind it
has a constant initializer -- which may itself name a third binding. This walks
that chain on demand over :class:`ModuleBindingReferences`, so a reference
agrees with ordinary name resolution wherever it is written.

The chain is a fixpoint with one interesting failure: a binding defined in
terms of itself never becomes constant, and reporting that as "not a constant
expression" would name the symptom rather than the cause, so a cycle raises its
own diagnostic when the chain closes.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from agnette.agl.attributes import is_param_declaration
from agnette.agl.modules.ids import ModuleId
from agnette.agl.scope import ModuleResolution
from agnette.agl.scope.bindings import ModuleBindingReferences, initialization_cycle
from agnette.agl.scope.instance_keys import display_name
from agnette.agl.scope.symbols import BinderKind
from agnette.agl.syntax.constants import is_constant_expression
from agnette.agl.syntax.nodes import (
    Expr,
    InterpSegment,
    VarDecl,
    VarRef,
    static_binding_node_id,
)
from agnette.agl.syntax.types import TypeExpr
from agnette.agl.syntax.visitor import walk
from agnette.agl.typecheck.env import AglTypeError

__all__ = ["ModuleConstantBindings"]

_DEFERRED_KINDS = frozenset(
    {BinderKind.function_binding, BinderKind.evidence_binding, BinderKind.instance_binding}
)


class ModuleConstantBindings:
    """One module's static bindings, classified as constant or not.

    Built per module and queried per reference. ``is_constructor`` and
    ``is_constant_builtin`` are the caller's own classifications, so the
    constant rule a binding's initializer answers to is exactly the one the
    referring position answers to.
    """

    def __init__(
        self,
        resolved: ModuleResolution,
        module_id: ModuleId,
        *,
        is_constructor: Callable[[int], bool],
        is_constant_builtin: Callable[[int], bool] = lambda _node_id: False,
        is_constant_hole: Callable[[int], bool] = lambda _node_id: True,
    ) -> None:
        self._references = ModuleBindingReferences(resolved, module_id)
        self._is_constructor = is_constructor
        self._is_constant_builtin = is_constant_builtin
        self._is_constant_hole = is_constant_hole
        self._constant: dict[int, bool] = {}
        self._fixed: dict[int, bool] = {}
        self._var_reads: dict[int, VarRef | None] = {}
        self._holes: dict[int, bool] = {}
        self._folding: list[int] = []

    def is_constant_reference(self, node_id: int) -> bool:
        """Whether the reference *node_id* names a constant of this module."""
        declaration = self._references.declaration_for(node_id)
        if declaration is None:
            return False
        return self._is_constant_binding(static_binding_node_id(declaration))

    def is_constant(self, expr: Expr) -> bool:
        """Whether *expr* is a constant expression in this module."""
        return self._is_constant(expr, self.is_constant_reference)

    def is_fixed(self, expr: Expr) -> bool:
        """Whether *expr* is constant through fixed bindings only (see ``initializer_for``)."""
        cached = self._fixed.get(expr.node_id)
        if cached is not None:
            return cached
        fixed = self._is_constant(expr, self._is_fixed_reference)
        self._fixed[expr.node_id] = fixed
        return fixed

    def var_read(self, expr: Expr) -> VarRef | None:
        """Return the reference through which constant *expr* reads a ``var``, if any.

        Follows each binding *expr* names into its initializer, so a ``let`` reading a
        ``var`` counts; the reference returned names the ``var`` itself. *expr* must be
        known constant (``is_constant``), so the chain is acyclic.
        """
        found: list[VarRef] = []

        def visit(node: object) -> None:
            if found or not isinstance(node, VarRef):
                return
            declaration = self._references.declaration_for(node.node_id)
            if isinstance(declaration, VarDecl):
                found.append(node)
            elif declaration is not None:
                if declaration.node_id not in self._var_reads:
                    self._var_reads[declaration.node_id] = self.var_read(declaration.value)
                inner = self._var_reads[declaration.node_id]
                if inner is not None:
                    found.append(inner)

        walk(expr, visit)
        return found[0] if found else None

    def reaches_hole(self, expr: Expr) -> bool:
        """Whether *expr*, or the initializer of a binding it reads, has a template hole."""
        found = False

        def visit(node: object) -> None:
            nonlocal found
            if isinstance(node, InterpSegment):
                found = True
            elif not found and isinstance(node, VarRef):
                declaration = self._references.declaration_for(node.node_id)
                if declaration is None:
                    return
                if declaration.node_id not in self._holes:
                    self._holes[declaration.node_id] = False
                    self._holes[declaration.node_id] = self.reaches_hole(declaration.value)
                found = self._holes[declaration.node_id]

        walk(expr, visit)
        return found

    def is_constant_instance_value(self, expr: Expr) -> bool:
        """Whether *expr* is a constant expression that may also hold deferred reads.

        An instance value runs when the module initialises, so it may only construct values;
        what it holds without evaluating (lambdas, functions, instances, givens) is free.
        """
        return self._is_constant(expr, self.is_constant_reference, self._is_deferred_reference)

    def _is_constant(
        self,
        expr: Expr,
        is_module_constant: Callable[[int], bool],
        is_deferred_reference: Callable[[int], bool] | None = None,
    ) -> bool:
        return is_constant_expression(
            expr,
            is_constructor=self._is_constructor,
            is_constant_builtin=self._is_constant_builtin,
            is_module_constant=is_module_constant,
            is_deferred_reference=is_deferred_reference,
            is_constant_hole=self._is_constant_hole,
        )

    def _is_deferred_reference(self, node_id: int) -> bool:
        """Whether the reference *node_id* names a function, instance or given."""
        reference = self._references.reference(node_id)
        return reference is not None and reference.kind in _DEFERRED_KINDS

    def _is_fixed_reference(self, node_id: int) -> bool:
        """Constant reference whose chain of initializers names fixed bindings only.

        Checking constancy first also rejects a cyclic chain before it is walked.
        """
        if not self.is_constant_reference(node_id):
            return False
        initializer = self.initializer_for(node_id)
        return initializer is not None and self.is_fixed(initializer[0])

    def initializer_for(self, node_id: int) -> tuple[Expr, TypeExpr | None] | None:
        """Return the initializer and declared type *node_id* (a ``VarRef``) names.

        ``None`` when the reference names no declaration this module tracks,
        or names a ``var`` or an ``@param let`` — a fixed binding only, since
        a ``var`` may be reassigned and an ``@param let``'s value varies per
        run, so neither is safe to fold as a compile-time constant even
        though its own initializer is otherwise constant-shaped. Applied at
        each step of a chase, so a chain through one (``let a = k``) is
        covered too.

        *node_id* is assumed already known constant
        (``is_constant_expression``/``is_constant_reference``, the same
        classification a caller has already used to decide whether to look
        here at all) — calling this on a reference that is not is the
        caller's error.
        """
        declaration = self._references.declaration_for(node_id)
        if declaration is None:
            return None
        if isinstance(declaration, VarDecl) or is_param_declaration(declaration.attributes):
            return None
        return declaration.value, declaration.type_ann

    def dependencies(self, expr: Expr) -> frozenset[int]:
        """Return the declarations of this module that *expr* reads."""
        return self._references.dependencies(expr)

    def _is_constant_binding(self, declaration_node_id: int) -> bool:
        cached = self._constant.get(declaration_node_id)
        if cached is not None:
            return cached
        declaration = self._references.declarations[declaration_node_id]
        if declaration_node_id in self._folding:
            raise AglTypeError(
                f"Constant {declaration.name!r} is defined in terms of itself.",
                span=declaration.span,
            )
        self._folding.append(declaration_node_id)
        try:
            constant = self.is_constant(declaration.value)
        finally:
            self._folding.pop()
        self._constant[declaration_node_id] = constant
        return constant


def require_acyclic_initialization(modules: Iterable[ModuleBindingReferences]) -> None:
    """Reject initialization cycles among the supplied modules."""
    declaration = initialization_cycle(modules)
    if declaration is not None:
        raise AglTypeError(
            f"{display_name(declaration)!r} is defined in terms of itself.",
            span=declaration.span,
        )
