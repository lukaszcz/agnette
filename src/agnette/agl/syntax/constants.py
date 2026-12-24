"""Syntax-level detection of AgL constant expressions.

A constant expression is built only from literal syntax, container literals,
templates over constants, unary operators over constants, constructor
applications, designated root builtin calls, and references to the declaring
module's own constants. This is a pure predicate over the AST — it depends
only on :mod:`agnette.agl.syntax.nodes` — leaving type checking responsible for
deciding which references are constructors or module constants and for
validating the expression's declared type.
"""

from __future__ import annotations

from collections.abc import Callable

from agnette.agl.syntax.nodes import (
    ArrayLit,
    BoolLit,
    Call,
    DecimalLit,
    DictLit,
    EvidenceApply,
    Expr,
    InterpSegment,
    IntLit,
    Lambda,
    NullLit,
    StringLit,
    Template,
    TypeApply,
    UnaryNeg,
    UnaryNot,
    UnitLit,
    VarRef,
    is_complete_call,
)

__all__ = ["is_constant_expression"]


def is_constant_expression(
    expr: Expr,
    *,
    is_constructor: Callable[[int], bool],
    is_constant_builtin: Callable[[int], bool] = lambda _node_id: False,
    is_module_constant: Callable[[int], bool] = lambda _node_id: False,
    is_deferred_reference: Callable[[int], bool] | None = None,
    is_constant_hole: Callable[[int], bool] = lambda _node_id: True,
) -> bool:
    """Whether *expr* contains only constant construction.

    A unary operator over a constant operand is itself constant, so a negative
    number reads as the literal it looks like. A template is constant when
    every hole is and renders by no user code — an environment hole is an ordinary call, so
    it is not —
    and a reference is constant when it names a constant of its own module.
    A partial application is never constant.

    An instance value passes ``is_deferred_reference`` to widen the notion to what it
    constructs without running: a lambda, whose body is not evaluated, is constant, and so
    is a reference that merely names a value (a function, a named instance, a given).

    ``is_constructor``, ``is_constant_builtin``, ``is_module_constant`` and
    ``is_constant_hole`` (of a hole's node id) are
    supplied by the checked frontend artifact, keeping this syntax-level
    predicate independent of scope and typecheck internals. A constant builtin
    must be called through a :class:`VarRef`; a type-directed member call
    cannot prove builtin provenance.
    """

    def recur(sub_expr: Expr) -> bool:
        return is_constant_expression(
            sub_expr,
            is_constructor=is_constructor,
            is_constant_builtin=is_constant_builtin,
            is_module_constant=is_module_constant,
            is_deferred_reference=is_deferred_reference,
            is_constant_hole=is_constant_hole,
        )

    if isinstance(expr, (BoolLit, DecimalLit, IntLit, NullLit, StringLit, UnitLit)):
        return True
    if isinstance(expr, ArrayLit):
        return all(recur(element) for element in expr.elements)
    if isinstance(expr, DictLit):
        return all(recur(entry.key) and recur(entry.value) for entry in expr.entries)
    if isinstance(expr, (UnaryNeg, UnaryNot)):
        return recur(expr.operand)
    if isinstance(expr, Template):
        return all(
            is_constant_hole(segment.node_id) and recur(segment.expr)
            for segment in expr.segments
            if isinstance(segment, InterpSegment)
        )
    if isinstance(expr, Lambda):
        return is_deferred_reference is not None
    if isinstance(expr, VarRef):
        return (
            is_constructor(expr.node_id)
            or is_module_constant(expr.node_id)
            or (is_deferred_reference is not None and is_deferred_reference(expr.node_id))
        )
    if isinstance(expr, TypeApply):
        return recur(expr.expr)
    if isinstance(expr, EvidenceApply):
        return recur(expr.expr) and all(entry is None or recur(entry) for entry in expr.entries)
    if isinstance(expr, Call):
        # Builtin provenance is attached to calls speculatively for member
        # selection, so only a VarRef-rooted call can prove constancy here.
        is_root_builtin = isinstance(expr.callee, VarRef) and is_constant_builtin(expr.node_id)
        return is_complete_call(expr) and (
            is_root_builtin
            or (
                # Calling a deferred value would evaluate it: only constructors are callable.
                is_constant_expression(
                    expr.callee,
                    is_constructor=is_constructor,
                    is_constant_builtin=is_constant_builtin,
                    is_module_constant=is_module_constant,
                    is_constant_hole=is_constant_hole,
                )
                and all(entry is None or recur(entry) for entry in expr.evidence)
                and all(recur(argument) for argument in expr.args)
                and all(recur(argument.value) for argument in expr.named_args)
            )
        )
    return False
