"""Evidence evaluated at member invocation rather than trait value construction.

A function value captures its evidence when it is created. A polymorphic member receives
further givens with each call, so evidence of its implementation that reads those is
evaluated per call instead.
"""

from __future__ import annotations

from collections.abc import Mapping

from agnette.agl.scope.bindings import ModuleBindingReferences
from agnette.agl.semantics.evidence import (
    ExplicitEv,
    ImpliedEv,
    evidence_entries,
    evidence_reads,
    instance_reads,
    member_implied,
)
from agnette.agl.syntax.nodes import EvidenceApply, Expr, TypeApply
from agnette.agl.syntax.visitor import node_id_of, walk
from agnette.agl.typecheck.env import CheckedModule


def peel_applications(expr: Expr) -> tuple[Expr, dict[int, Expr]]:
    """Return the applied expression and its explicit evidence entries, indexed by id."""
    entries: dict[int, Expr] = {}
    while isinstance(expr, TypeApply | EvidenceApply):
        if isinstance(expr, EvidenceApply):
            entries.update((entry.node_id, entry) for entry in expr.entries if entry is not None)
        expr = expr.expr
    return expr, entries


def deferred_member_evidence(checked: CheckedModule) -> dict[int, frozenset[int]]:
    """Index each member reference's evidence operands that need its own givens."""
    deferred: dict[int, frozenset[int]] = {}
    if not checked.member_evidence_bases:
        return deferred
    for call_id, args in checked.argument_bindings.constructor_calls.items():
        signature = checked.constructor_signatures[call_id]
        for name, scheme in zip(signature.field_names, signature.field_schemes, strict=True):
            if scheme is None or name not in args:
                continue
            arg = args[name]
            base = checked.member_evidence_bases[arg.node_id]
            own = frozenset(
                (
                    *evidence_entries(scheme.constraints, checked.type_env.type_table, base=base),
                    *member_implied(
                        scheme.type_params, scheme.constraints, checked.type_env.type_table
                    ),
                )
            )
            core, explicit = peel_applications(arg)
            slots = frozenset(
                slot
                for slot, term in enumerate(checked.evidence.get(core.node_id, ()))
                if not own.isdisjoint(
                    _expression_givens(checked, explicit[term.entry])
                    if isinstance(term, ExplicitEv)
                    else evidence_reads((term,))
                )
            )
            if slots:
                deferred[core.node_id] = slots
    return deferred


def _expression_givens(checked: CheckedModule, expr: Expr) -> set[int | ImpliedEv]:
    """Collect solved given reads, including those captured by nested lambdas.

    Names can refer only to the enclosing declaration's givens, not to the
    additional givens supplied when the member is invoked.
    """
    used: set[int | ImpliedEv] = set()

    def collect(node: object) -> None:
        if (node_id := node_id_of(node)) is not None:
            used.update(evidence_reads(checked.evidence.get(node_id, ())))

    walk(expr, collect)
    return used


def initialization_bindings(
    checked: CheckedModule, deferred: Mapping[int, frozenset[int]] | None = None
) -> ModuleBindingReferences:
    """Static binding reads with deferred operands and their expressions excluded."""
    if deferred is None:
        deferred = deferred_member_evidence(checked)
    eager = dict(checked.evidence) if deferred else checked.evidence
    explicit: set[int] = set()
    for node_id, slots in deferred.items():
        terms = eager[node_id]
        eager[node_id] = tuple(term for slot, term in enumerate(terms) if slot not in slots)
        explicit.update(term.entry for slot in slots if isinstance(term := terms[slot], ExplicitEv))
    return ModuleBindingReferences(
        checked.resolved, checked.module_id, implicit=instance_reads(eager), deferred=explicit
    )
