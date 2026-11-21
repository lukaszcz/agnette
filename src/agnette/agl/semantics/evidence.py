"""Evidence terms: what a solved trait goal passes to the function that needs it.

A function with a trait in its constraint block takes one implicit leading argument per
*non-erased* entry, in block order (``Eq``/``Hashable`` are derived and erased). The
checker records, per occurrence node, one :class:`EvidenceTerm` for each of the callee's
non-erased entries; lowering turns the terms into operands.

- :class:`GivenEv` is evidence the enclosing declaration received: a constraint entry,
  reached through ``path`` through ``TraitDef.supertraits``.
- :class:`DecodableEv` is a type descriptor: the closed *type*, or a template over the type
  variables it mentions, whose descriptors ``args`` supply (one per variable of
  :func:`type_var_leaves`).
- :class:`ExplicitEv` is the value of an explicit ``::{…}`` entry, named by its node.
- :class:`InstanceEv` is the trait value of an instance, resolved implicitly or named as a
  value: the instance's declaration and the evidence its context takes, one term per
  evidence-taking context entry.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace

from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.semantics.traits import (
    ConstraintSpec,
    Givens,
    Solved,
    SuperStep,
    solve_goal,
)
from agnette.agl.semantics.type_table import TypeTable
from agnette.agl.semantics.types import TraitType, Type, TypeVarType, free_type_vars

__all__ = [
    "DecodableEv",
    "EvidenceTerm",
    "ExplicitEv",
    "GivenEv",
    "InstanceEv",
    "evidence_entries",
    "evidence_term",
    "given_entries",
    "instance_decls",
    "instance_terms",
    "instance_reads",
    "is_closed",
    "source_names_evidence",
    "takes_evidence",
    "type_var_leaves",
]


@dataclass(frozen=True, slots=True)
class GivenEv:
    """Evidence the enclosing declaration holds: constraint entry *entry*, projected by *path*."""

    entry: int
    path: tuple[SuperStep, ...] = ()


@dataclass(frozen=True, slots=True)
class DecodableEv:
    """A type's descriptor, composed from the descriptors *args* of its type-variable leaves."""

    type: Type
    args: tuple[EvidenceTerm, ...] = ()


@dataclass(frozen=True, slots=True)
class ExplicitEv:
    """The trait value of the explicit evidence entry whose expression has node id *entry*."""

    entry: int


@dataclass(frozen=True, slots=True)
class InstanceEv:
    """The trait value of the instance declared at *decl*, given context evidence *args*."""

    decl: int
    args: tuple[EvidenceTerm, ...] = ()


EvidenceTerm = GivenEv | DecodableEv | ExplicitEv | InstanceEv


def type_var_leaves(typ: Type) -> tuple[str, ...]:
    """Return the type variables of *typ* in the order a :class:`DecodableEv` supplies them."""
    return tuple(sorted(free_type_vars(typ)))


def given_entries(terms: Iterable[EvidenceTerm]) -> Iterator[int]:
    """Yield the constraint entries of the givens that *terms* read, templates included."""
    for term in terms:
        if isinstance(term, GivenEv):
            yield term.entry
        elif isinstance(term, (DecodableEv, InstanceEv)):
            yield from given_entries(term.args)


def is_closed(term: EvidenceTerm) -> bool:
    """Whether *term* reads no given and no explicit entry: it denotes one value everywhere."""
    if isinstance(term, (GivenEv, ExplicitEv)):
        return False
    return all(is_closed(arg) for arg in term.args)


def instance_terms(terms: Iterable[EvidenceTerm]) -> Iterator[InstanceEv]:
    """Yield the instance terms in *terms*, outermost first, context evidence included."""
    for term in terms:
        if isinstance(term, InstanceEv):
            yield term
        if isinstance(term, (DecodableEv, InstanceEv)):
            yield from instance_terms(term.args)


def instance_decls(terms: Iterable[EvidenceTerm]) -> Iterator[int]:
    """Yield the declarations of the instances that *terms* use, context evidence included."""
    for term in instance_terms(terms):
        yield term.decl


def instance_reads(evidence: Mapping[int, tuple[EvidenceTerm, ...]]) -> dict[int, frozenset[int]]:
    """Return, per occurrence with evidence, the instances its evidence evaluates."""
    return {
        node_id: reads
        for node_id, terms in evidence.items()
        if (reads := frozenset(instance_decls(terms)))
    }


def takes_evidence(trait: TraitType, table: TypeTable) -> bool:
    """Whether a constraint on *trait* takes evidence: every non-erased trait does."""
    kind = table.builtin_trait_kind(trait)
    return kind is None or not kind.erased


def source_names_evidence(kind: BuiltinTrait | None) -> bool:
    """Whether source may name or supply the evidence of a trait: user traits only."""
    return kind is None


def evidence_entries(constraints: Sequence[ConstraintSpec], table: TypeTable) -> tuple[int, ...]:
    """Return the indices of *constraints* that take evidence: every non-erased entry."""
    return tuple(
        index
        for index, constraint in enumerate(constraints)
        if takes_evidence(constraint.trait, table)
    )


def evidence_term(
    goal: TraitType, solved: Solved, table: TypeTable, givens: Givens
) -> EvidenceTerm | None:
    """Return the evidence for *goal*, solved as *solved* under *givens*; ``None`` if erased.

    An instance is its declaration applied to the evidence of its context goals. A given solves
    the goal by itself. A derived ``Decodable`` is the type's descriptor, built
    from the givens that supply each of its type-variable leaves.
    """
    if not takes_evidence(goal, table):
        return None
    if solved.instance is not None:
        context = (
            evidence_term(required, result, table, givens)
            for required, result in solved.instance.context
        )
        return InstanceEv(
            solved.instance.instance.decl_node_id,
            tuple(term for term in context if term is not None),
        )
    if solved.given is not None:
        return GivenEv(solved.given.entry, solved.given.path)
    typ = goal.type_args[0]
    leaves = []
    for name in type_var_leaves(typ):
        leaf = solve_goal(replace(goal, type_args=(TypeVarType(name),)), table, givens)
        assert isinstance(leaf, Solved) and leaf.given is not None
        leaves.append(GivenEv(leaf.given.entry, leaf.given.path))
    return DecodableEv(typ, tuple(leaves))
