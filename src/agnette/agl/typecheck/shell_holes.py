"""Static analysis of the holes in templates that reach a shell command.

A shell command is the argument a direct call binds to a parameter declared
``@shell-command``. :func:`checked_templates` finds the template literals whose
text becomes it. A hole that fully applies a function declared
``@shell-quoted`` — every ``%!{…}`` hole does — is a quoting call
(:func:`calls_shell_quoted_function`); one fully applying a function declared
``@exempts`` for a warning is exempt from it (:func:`calls_exempt_function`).
:func:`check_command_holes` raises ``unquoted-exec-hole`` for the holes that
carry neither a scalar, a constant, a quoting call nor an exempt call, and
``shell-quoted-hole`` for quoting calls inside the author's own shell quotes.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Protocol

from agnette.agl.diagnostics import Diagnostic, warning_diagnostic
from agnette.agl.scope.symbols import BinderKind, BindingRef, ConstructorRef
from agnette.agl.semantics.type_table import MethodDef
from agnette.agl.semantics.types import BoolType, DecimalType, IntType, Type
from agnette.agl.syntax.module_constants import FoldFailure, fold_hole_text
from agnette.agl.syntax.nodes import (
    Call,
    Expr,
    InterpSegment,
    Item,
    Placeholder,
    Template,
    TextSegment,
    VarRef,
    result_positions,
)
from agnette.agl.typecheck.constant_bindings import ModuleConstantBindings
from agnette.agl.typecheck.env import FunctionSignature, TypeEnvironment
from agnette.agl.warnings import SHELL_QUOTED_HOLE, UNQUOTED_EXEC_HOLE, StaticWarning
from agnette.util.posix_shell import HoleKind, QuoteState, hole_quote_states

__all__ = [
    "HoleCheckCtx",
    "calls_exempt_function",
    "calls_shell_quoted_function",
    "check_command_holes",
    "checked_templates",
]

_UNQUOTED = (
    "This hole inserts its value into the shell command verbatim. Quote it "
    "with '%!{…}' ('%!${NAME}' for an environment variable), or mark a "
    "deliberate splice with 'shell-raw'."
)
_HAND_QUOTED = " Quotes written around the hole do not protect the value."
_QUOTED = (
    "This hole quotes its value itself; inside quotes you wrote, its quotes become literal "
    "text or cancel the surrounding ones. Remove the surrounding quotes."
)


class HoleCheckCtx(Protocol):
    """The checker surface the hole analysis reads."""

    _env: TypeEnvironment
    _method_selections: dict[int, MethodDef]

    @property
    def _constant_bindings(self) -> ModuleConstantBindings: ...

    def _node_type(self, node_id: int) -> Type: ...

    def _is_fixed_constant_expr(self, expr: Expr) -> bool: ...

    def _is_derived_hole(self, segment_id: int) -> bool: ...

    def _binding_for(self, node_id: int) -> BindingRef: ...

    def _constructor_ref_for(self, node_id: int) -> ConstructorRef | None: ...

    def _append_warning(self, warning: Diagnostic) -> None: ...


def checked_templates(command: Item) -> Iterator[Template]:
    """Yield the template literals in *command*'s result positions.

    Only result positions are followed (:func:`result_positions`): bindings, pipes
    and operators do not make a template reach the command.
    """
    for item in result_positions(command):
        if isinstance(item, Template):
            yield item


def calls_exempt_function(expr: Expr, warning: StaticWarning, ctx: HoleCheckCtx) -> bool:
    """Whether *expr* fully applies a function or method whose declaration exempts *warning*."""
    signature = _called_signature(expr, ctx)
    return signature is not None and warning.name in signature.exempts


def calls_shell_quoted_function(expr: Expr, ctx: HoleCheckCtx) -> bool:
    """Whether *expr* fully applies a function or method declared ``@shell-quoted``.

    Identified by the resolved declaration, so the spelling of the call does not matter.
    """
    signature = _called_signature(expr, ctx)
    return signature is not None and signature.shell_quoted


def _called_signature(expr: Expr, ctx: HoleCheckCtx) -> FunctionSignature | None:
    """The declared signature of a fully applied function or method call, if any."""
    if not isinstance(expr, Call):
        return None
    if any(isinstance(arg, Placeholder) for arg in expr.args) or any(
        isinstance(arg.value, Placeholder) for arg in expr.named_args
    ):
        return None
    callee = expr.callee
    declaration: int | None = None
    if isinstance(callee, VarRef):
        ref = _function_binding(callee, ctx)
        declaration = None if ref is None else ref.decl_node_id
    else:  # method selections are keyed by the callee `FieldAccess` node
        method = ctx._method_selections.get(callee.node_id)
        declaration = None if method is None else method.decl_node_id
    if declaration is None:
        return None
    return ctx._env.get_function_signature_by_node_id(declaration)


def _function_binding(callee: VarRef, ctx: HoleCheckCtx) -> BindingRef | None:
    """The function declaration *callee* names, or ``None`` for a constructor or other binding."""
    if ctx._constructor_ref_for(callee.node_id) is not None:
        return None
    ref = ctx._binding_for(callee.node_id)
    return ref if ref.kind is BinderKind.function_binding else None


def check_command_holes(command: Expr, ctx: HoleCheckCtx) -> None:
    """Warn on the holes of the templates reaching *command*.

    ``unquoted-exec-hole`` marks each plain hole carrying runtime data: a hole is exempt when
    its type is ``int``, ``decimal`` or ``bool`` or it is a constant expression over fixed
    bindings (never a ``var`` or ``@param``), either shown by no custom instance, or when it
    fully applies a quoting function or a
    function exempting the warning. ``shell-quoted-hole`` marks a quoting call (every
    ``%!{…}``) inside shell quotes the author wrote, as judged by :func:`hole_quote_states`.
    """
    for template in checked_templates(command):
        states = _hole_states(template, ctx)
        for segment in template.segments:
            if not isinstance(segment, InterpSegment):
                continue
            quoted = states.get(segment.node_id) in (QuoteState.SINGLE, QuoteState.DOUBLE)
            if calls_shell_quoted_function(segment.expr, ctx):
                if quoted:
                    ctx._append_warning(
                        warning_diagnostic(SHELL_QUOTED_HOLE, _QUOTED, segment.span)
                    )
            elif not _is_exempt_hole(segment, ctx):
                message = _UNQUOTED + (_HAND_QUOTED if quoted else "")
                ctx._append_warning(warning_diagnostic(UNQUOTED_EXEC_HOLE, message, segment.span))


def _hole_states(template: Template, ctx: HoleCheckCtx) -> dict[int, QuoteState]:
    """The quote state of each hole of *template* that stays in the scan, by node id.

    A constant hole is spliced into the text as its folded value and has no state. Any
    other hole is a word when it fully applies a quoting function or is a scalar, else opaque.
    """
    fragments = [""]
    kinds: list[HoleKind] = []
    holes: list[int] = []
    for segment in template.segments:
        if isinstance(segment, TextSegment):
            fragments[-1] += segment.text
        elif (constant := _constant_text(segment, ctx)) is not None:
            fragments[-1] += constant
        else:
            holes.append(segment.node_id)
            kinds.append(
                HoleKind.WORD
                if calls_shell_quoted_function(segment.expr, ctx) or _is_scalar(segment, ctx)
                else HoleKind.OPAQUE
            )
            fragments.append("")
    return dict(zip(holes, hole_quote_states(fragments, kinds), strict=True))


def _constant_text(segment: InterpSegment, ctx: HoleCheckCtx) -> str | None:
    """The text a hole of a fixed constant renders as, or ``None`` if it is not foldable."""
    if not (ctx._is_derived_hole(segment.node_id) and ctx._is_fixed_constant_expr(segment.expr)):
        return None
    folded = fold_hole_text(segment.expr, initializer_for=ctx._constant_bindings.initializer_for)
    return None if isinstance(folded, FoldFailure) else folded


def _is_scalar(segment: InterpSegment, ctx: HoleCheckCtx) -> bool:
    """Whether the hole inserts a number or bool, shown by no custom instance."""
    return isinstance(
        ctx._node_type(segment.expr.node_id), (IntType, DecimalType, BoolType)
    ) and ctx._is_derived_hole(segment.node_id)


def _is_exempt_hole(segment: InterpSegment, ctx: HoleCheckCtx) -> bool:
    return (
        _is_scalar(segment, ctx)
        or (ctx._is_derived_hole(segment.node_id) and ctx._is_fixed_constant_expr(segment.expr))
        or calls_exempt_function(segment.expr, UNQUOTED_EXEC_HOLE, ctx)
    )
