"""Hidden evidence of generic functions: the constraints they need without writing them.

Checking a body records, per function, the needs its own evidence reads (:class:`ImpliedEv`)
and each generic declaration it uses, with the type arguments (:class:`GenericUse`). Once an
import SCC's bodies are checked, :func:`complete_implied` takes the least fixpoint of the
needs over those uses and appends to each use the hidden evidence its callee takes.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from agnette.agl.semantics.evidence import EvidenceTerm, ImpliedEv, implied_order
from agnette.agl.semantics.traits import Givens
from agnette.agl.semantics.types import Type

__all__ = ["GenericUse", "ImpliedModule", "NeedNode", "complete_implied"]


@dataclass(slots=True)
class NeedNode:
    """A generic function, which may take hidden evidence for its type parameters."""

    decl: int
    type_params: tuple[str, ...]
    #: An insertion-ordered set.
    needs: dict[ImpliedEv, None] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class GenericUse:
    """A call or function value, at *node_id*, of the generic declaration *callee*.

    *caller* is the function it occurs in, if that may take hidden evidence, and *givens*
    are the constraints in scope there.
    """

    node_id: int
    callee: int
    type_args: Mapping[str, Type]
    caller: NeedNode | None
    givens: Givens


class ImpliedModule(Protocol):
    """What one checked module contributes to the fixpoint."""

    @property
    def need_nodes(self) -> Mapping[int, NeedNode]:
        """The module's generic functions, by declaration id."""
        ...

    @property
    def generic_uses(self) -> Mapping[int, GenericUse]:
        """The module's uses of generic declarations, by node id."""
        ...

    def implied_evidence(self, use: GenericUse, need: ImpliedEv) -> EvidenceTerm:
        """Solve the callee's *need* at *use*, recording what that needs of the caller."""
        ...

    def complete_evidence(self, node_id: int, terms: Iterable[EvidenceTerm]) -> None:
        """Append *terms* to the evidence of the occurrence at *node_id*."""
        ...


def complete_implied(
    modules: Sequence[ImpliedModule], constraints: dict[int, tuple[ImpliedEv, ...]]
) -> None:
    """Infer the hidden entries of *modules*' functions and complete their uses' evidence.

    *constraints* maps every already final declaration with hidden entries to them; the
    entries of *modules*' functions are added to it.
    """
    nodes = {decl: node for module in modules for decl, node in module.need_nodes.items()}
    for decl in nodes:
        constraints.pop(decl, None)
    #: The uses of each callee that has or may get hidden entries.
    uses: dict[int, list[tuple[ImpliedModule, GenericUse, dict[ImpliedEv, EvidenceTerm]]]] = {}
    for module in modules:
        for use in module.generic_uses.values():
            if use.callee in nodes or use.callee in constraints:
                uses.setdefault(use.callee, []).append((module, use, {}))
    pending = [(decl, need) for decl, node in nodes.items() for need in node.needs]
    pending.extend((decl, need) for decl in uses for need in constraints.get(decl, ()))
    # Needs only grow and are finitely many, so each is solved once per use.
    while pending:
        callee, need = pending.pop()
        for module, use, terms in uses.get(callee, ()):
            caller = use.caller
            known = 0 if caller is None else len(caller.needs)
            terms[need] = module.implied_evidence(use, need)
            if caller is not None:
                pending.extend((caller.decl, new) for new in list(caller.needs)[known:])
    for decl, node in nodes.items():
        if node.needs:
            constraints[decl] = implied_order(node.needs, node.type_params)
    for callee, callee_uses in uses.items():
        for module, use, terms in callee_uses:
            if terms:
                module.complete_evidence(use.node_id, (terms[need] for need in constraints[callee]))
