"""Evidence terms: what a solved trait goal passes to the function that needs it.

A function with a trait in its constraint block takes one implicit leading argument per
*non-erased* entry, in block order (``Eq``/``Hashable`` are derived and erased). The
checker records, per occurrence node, one :class:`EvidenceTerm` for each of the callee's
non-erased entries; lowering turns the terms into operands.

- :class:`GivenEv` is evidence the enclosing declaration received: a constraint entry,
  reached through ``path`` through ``TraitDef.supertraits``.
- :class:`ImpliedEv` is evidence the enclosing function received without a written entry,
  for one of its type parameters: an implied trait's behaviour, or its type term. A
  function's hidden entries follow its written ones, in the order of :func:`implied_order`.
- :class:`DecodableEv` is a type descriptor: the closed *type*, or a template over the type
  variables it mentions, whose descriptors ``args`` supply (one per variable of
  :func:`type_var_leaves`).
- :class:`TermEv` is a type term, a template over the type variables of a type, whose terms
  ``args`` supply (one per variable of :func:`type_var_leaves`); a type descriptor supplies
  a term too. :class:`RigidTermEv` is the term of a variable no evidence names.
- :class:`DerivedEv` is the derived behaviour of a builtin trait with members, on a type
  no instance matches, composed from the evidence of its parts (a ``Show``'s: that of each
  type variable; a ``Parse``'s: the type's descriptor); a ``Show``'s *plan* names the
  instances and arguments the values within it use.
- A ``Parse`` value reads its type in the derived way where its own ``parse`` fails. An
  instance's value is told what it reads by a :class:`ParseTargetEv`, the value of a generic
  one by a :class:`CompletedParseEv`.
- :class:`ExplicitEv` is the value of an explicit ``::{…}`` entry, named by its node.
- :class:`InstanceEv` is the trait value of an instance, resolved implicitly or named as a
  value: the instance's declaration and the evidence its context takes, one term per
  evidence-taking context entry.
"""

from __future__ import annotations

import enum
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace

from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.ir.show_plans import ShowPlan
from agnette.agl.semantics.show_plans import analyze_show
from agnette.agl.semantics.traits import (
    NO_GIVENS,
    ConstraintSpec,
    Givens,
    InstanceUse,
    Solved,
    SuperStep,
    solve_goal,
    type_var_leaves,
)
from agnette.agl.semantics.type_table import TypeTable
from agnette.agl.semantics.types import TraitType, Type, TypeVarType, same_identity

__all__ = [
    "CompletedParseEv",
    "DecodableEv",
    "term_evidence",
    "TypeNeed",
    "TermEv",
    "RigidTermEv",
    "DerivedEv",
    "EvidenceTerm",
    "ExplicitEv",
    "GivenEv",
    "HostEvidenceTerms",
    "HostTerm",
    "ImpliedEv",
    "NeedKind",
    "InstanceEv",
    "ParseTargetEv",
    "evidence_entries",
    "evidence_reads",
    "evidence_term",
    "given_entries",
    "host_show_term",
    "implied_order",
    "instance_decls",
    "instance_terms",
    "instance_reads",
    "renders_custom",
    "is_closed",
    "parse_target",
    "source_names_evidence",
    "takes_evidence",
    "term_operands",
    "type_var_leaves",
    "walk_evidence",
]


@dataclass(frozen=True, slots=True)
class GivenEv:
    """Evidence the enclosing declaration holds: constraint entry *entry*, projected by *path*."""

    entry: int
    path: tuple[SuperStep, ...] = ()


class TypeNeed(enum.Enum):
    """A need for a type parameter other than a trait's behaviour."""

    TERM = "term"  # the term of the type it stands for


#: What hidden evidence provides for a type parameter: the behaviour of an implied trait,
#: or its type term.
type NeedKind = BuiltinTrait | TypeNeed

#: Every kind, in the order of hidden entries.
_NEED_KINDS: tuple[NeedKind, ...] = (*BuiltinTrait, *TypeNeed)


@dataclass(frozen=True, slots=True)
class ImpliedEv:
    """Hidden evidence of the enclosing function: *kind* for its type parameter *type_var*."""

    kind: NeedKind
    type_var: str


@dataclass(frozen=True, slots=True, eq=False)
class _TypedEv:
    """Evidence naming a type, whose aliases distinguish it."""

    type: Type
    args: tuple[EvidenceTerm, ...] = ()

    def _key(self) -> tuple[object, ...]:
        return (type(self), self.args)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, _TypedEv):
            return NotImplemented
        return self._key() == other._key() and same_identity(self.type, other.type)

    def __hash__(self) -> int:
        return hash((self._key(), self.type))


@dataclass(frozen=True, slots=True, eq=False)
class DecodableEv(_TypedEv):
    """A type's descriptor, composed from the descriptors *args* of its type-variable leaves."""


@dataclass(frozen=True, slots=True, eq=False)
class TermEv(_TypedEv):
    """A type's term, composed from the terms *args* of its type-variable leaves."""


@dataclass(frozen=True, slots=True)
class RigidTermEv:
    """The term of a type variable whose actual type is unknown: it stands for itself."""

    type_var: str


@dataclass(frozen=True, slots=True, eq=False)
class DerivedEv(_TypedEv):
    """The derived behaviour of *trait* on *type*, composed from the evidence *args*.

    A ``Show`` that may run custom instances, of its own or given by *args*, renders by its
    *plan*.
    """

    trait: BuiltinTrait = field(kw_only=True)
    plan: ShowPlan | None = field(default=None, kw_only=True)

    def _key(self) -> tuple[object, ...]:
        return (type(self), self.args, self.trait, self.plan)


@dataclass(frozen=True, slots=True)
class ExplicitEv:
    """The trait value of the explicit evidence entry whose expression has node id *entry*."""

    entry: int


@dataclass(frozen=True, slots=True)
class InstanceEv:
    """The trait value of the instance declared at *decl*, given context evidence *args*."""

    decl: int
    args: tuple[EvidenceTerm, ...] = ()


@dataclass(frozen=True, slots=True, eq=False)
class ParseTargetEv(_TypedEv):
    """The type a ``Parse`` value reads: *type*, with the descriptor evidence of its derived
    reading as *args*, empty where it is not known to be ``Decodable``.
    """

    @property
    def decodable(self) -> EvidenceTerm | None:
        """The descriptor evidence, ``None`` where the type is not known to be ``Decodable``."""
        return self.args[0] if self.args else None


@dataclass(frozen=True, slots=True)
class CompletedParseEv:
    """The ``Parse`` value *value* of a generic instance, completed to read *target*."""

    value: InstanceEv
    target: ParseTargetEv


EvidenceTerm = (
    GivenEv
    | ImpliedEv
    | DecodableEv
    | TermEv
    | RigidTermEv
    | DerivedEv
    | ExplicitEv
    | InstanceEv
    | ParseTargetEv
    | CompletedParseEv
)


@dataclass(frozen=True, slots=True)
class HostTerm:
    """The evidence of one trait that the host uses a parameter's type with.

    ``evidence`` is that of the type, or with ``wraps`` of the value type of its
    ``Option``/``Optional``.
    """

    evidence: EvidenceTerm
    wraps: bool


@dataclass(frozen=True, slots=True)
class HostEvidenceTerms:
    """What the host uses a parameter with, one optional entry per trait."""

    parse: HostTerm | None = None
    complete: HostTerm | None = None

    def entries(self) -> tuple[HostTerm, ...]:
        """The entries it has."""
        return tuple(entry for entry in (self.parse, self.complete) if entry is not None)


def term_evidence(typ: Type, leaf: Callable[[str], EvidenceTerm]) -> EvidenceTerm:
    """Return the evidence of *typ*'s term, *leaf* giving that of each of its type variables.

    A bare type variable, not reached through an alias, is its leaf's evidence itself.
    """
    if isinstance(typ, TypeVarType) and not typ.aliases:
        return leaf(typ.name)
    return TermEv(typ, tuple(leaf(name) for name in type_var_leaves(typ)))


def implied_order(
    needs: Collection[ImpliedEv], type_params: Sequence[str]
) -> tuple[ImpliedEv, ...]:
    """Order hidden entries: by type parameter of the signature, then by kind."""
    return tuple(
        need
        for name in type_params
        for kind in _NEED_KINDS
        if (need := ImpliedEv(kind, name)) in needs
    )


def term_operands(term: EvidenceTerm) -> tuple[EvidenceTerm, ...]:
    """Return the terms *term* is built from."""
    match term:
        case DecodableEv() | TermEv() | DerivedEv() | InstanceEv() | ParseTargetEv():
            return term.args
        case CompletedParseEv(value=value, target=target):
            return (value, target)
        case _:
            return ()


def walk_evidence(terms: Iterable[EvidenceTerm]) -> Iterator[EvidenceTerm]:
    """Walk evidence outermost first, visiting each shared node once."""
    seen: dict[int, EvidenceTerm] = {}
    pending = [iter(terms)]
    while pending:
        for term in pending[-1]:
            if id(term) in seen:
                continue
            seen[id(term)] = term
            yield term
            if operands := term_operands(term):
                pending.append(iter(operands))
                break
        else:
            pending.pop()


def given_entries(terms: Iterable[EvidenceTerm]) -> Iterator[int]:
    """Yield the constraint entries of the givens that *terms* read, templates included."""
    return (term.entry for term in walk_evidence(terms) if isinstance(term, GivenEv))


def evidence_reads(terms: Iterable[EvidenceTerm]) -> Iterator[int | ImpliedEv]:
    """Yield the evidence parameters *terms* read: constraint entries and hidden entries."""
    for term in walk_evidence(terms):
        if isinstance(term, GivenEv):
            yield term.entry
        elif isinstance(term, ImpliedEv):
            yield term


def is_closed(term: EvidenceTerm) -> bool:
    """Whether *term* reads no evidence parameter and no explicit entry.

    Such a term denotes one value everywhere.
    """
    return not any(
        isinstance(node, (GivenEv, ImpliedEv, ExplicitEv)) for node in walk_evidence((term,))
    )


def instance_terms(terms: Iterable[EvidenceTerm]) -> Iterator[InstanceEv]:
    """Yield the instance terms in *terms*, outermost first, context evidence included."""
    return (term for term in walk_evidence(terms) if isinstance(term, InstanceEv))


def instance_decls(terms: Iterable[EvidenceTerm]) -> Iterator[int]:
    """Yield the declarations of the instances that *terms* use, context evidence included."""
    for term in walk_evidence(terms):
        if isinstance(term, InstanceEv):
            yield term.decl
        elif isinstance(term, DerivedEv) and term.plan is not None:
            yield from term.plan.instances


def instance_reads(evidence: Mapping[int, tuple[EvidenceTerm, ...]]) -> dict[int, frozenset[int]]:
    """Return, per occurrence with evidence, the instances its evidence evaluates."""
    return {
        node_id: reads
        for node_id, terms in evidence.items()
        if (reads := frozenset(instance_decls(terms)))
    }


def renders_custom(term: EvidenceTerm) -> bool:
    """Whether rendering by the ``Show`` evidence *term* may run a custom instance."""
    return not isinstance(term, DerivedEv) or term.plan is not None


def takes_evidence(trait: TraitType, table: TypeTable) -> bool:
    """Whether a constraint on *trait* takes evidence: every non-erased trait does."""
    kind = table.builtin_trait_kind(trait)
    return kind is None or not kind.erased


def source_names_evidence(kind: BuiltinTrait | None) -> bool:
    """Whether source may name or supply the evidence of a trait."""
    return kind is None or kind.accepts_instances


def evidence_entries(
    constraints: Sequence[ConstraintSpec], table: TypeTable, *, base: int = 0
) -> tuple[int, ...]:
    """Return the non-erased constraint indices, numbered from *base*."""
    return tuple(
        index
        for index, constraint in enumerate(constraints, start=base)
        if takes_evidence(constraint.trait, table)
    )


def evidence_term(
    goal: TraitType,
    solved: Solved,
    table: TypeTable,
    givens: Givens,
    implied: Callable[[ImpliedEv], EvidenceTerm],
) -> EvidenceTerm | None:
    """Return the evidence for *goal*, solved as *solved* under *givens*; ``None`` if erased.

    An instance is its declaration applied to the evidence of its context goals. A given solves
    the goal by itself. A derived ``Decodable`` is the type's descriptor, built from the givens
    that supply each of its type-variable leaves. A derived trait with members is a
    :class:`DerivedEv` of the evidence of its parts, except that on a bare type variable any
    but ``Parse`` is whatever *implied* answers. The value of a generic ``Parse`` instance is
    completed to read the goal's type. An instance use shared between contexts yields one
    term, shared by identity, so the term is a DAG and never unfolds into a tree.
    """
    if not takes_evidence(goal, table):
        return None
    if not _composed(solved):
        return _leaf_evidence(goal, solved, table, givens, implied)

    memo: dict[int, EvidenceTerm] = {}
    pending = [(goal, solved, iter(_parts(solved)), list[EvidenceTerm]())]
    while True:
        composed, current, parts, args = pending[-1]
        for required, result in parts:
            if not takes_evidence(required, table):
                continue
            if not _composed(result):
                args.append(_leaf_evidence(required, result, table, givens, implied))
            elif (cached := memo.get(id(result.instance or result))) is not None:
                args.append(cached)
            else:
                pending.append((required, result, iter(_parts(result)), []))
                break
        else:
            term: EvidenceTerm
            if current.instance is not None:
                term = _instance_evidence(composed, current.instance, tuple(args), table, givens)
            else:
                kind = table.builtin_trait_kind(composed)
                assert kind is not None
                term = _derived(kind, composed.type_args[0], tuple(args), table)
            pending.pop()
            if not pending:
                return term
            memo[id(current.instance or current)] = term
            pending[-1][3].append(term)


def _derived(
    kind: BuiltinTrait, typ: Type, args: tuple[EvidenceTerm, ...], table: TypeTable
) -> DerivedEv:
    plan = analyze_show(typ, table).plan if kind is BuiltinTrait.SHOW else None
    # Arguments that run no user code leave a type without instances the derived one.
    if plan is not None and not plan.instances and not any(map(renders_custom, args)):
        plan = None
    return DerivedEv(typ, args, trait=kind, plan=plan)


def _composed(solved: Solved) -> bool:
    """Whether the evidence of *solved* is built from that of other goals."""
    return solved.instance is not None or bool(solved.derived)


def _parts(solved: Solved) -> tuple[tuple[TraitType, Solved], ...]:
    """Return the goals whose evidence that of *solved* is built from."""
    return solved.derived if solved.instance is None else solved.instance.context


def _instance_evidence(
    goal: TraitType,
    use: InstanceUse,
    args: tuple[EvidenceTerm, ...],
    table: TypeTable,
    givens: Givens,
) -> InstanceEv | CompletedParseEv:
    """Return the evidence for *goal* of the instance *use*, given its context evidence *args*.

    A generic ``Parse`` instance cannot know at its declaration what it reads, so its value is
    completed here; any other is complete where it is declared.
    """
    value = InstanceEv(use.instance.decl_node_id, args)
    if table.builtin_trait_kind(goal) is not BuiltinTrait.PARSE or not use.instance.type_params:
        return value
    return CompletedParseEv(value, parse_target(goal.type_args[0], table, givens))


def parse_target(typ: Type, table: TypeTable, givens: Givens) -> ParseTargetEv:
    """Return what a ``Parse`` value of *typ* built under *givens* reads."""
    goal = table.builtin_trait(BuiltinTrait.DECODABLE, (typ,))
    solved = solve_goal(goal, table, givens)
    if not isinstance(solved, Solved):
        return ParseTargetEv(typ)
    return ParseTargetEv(typ, (_decodable_evidence(goal, solved, table, givens),))


def host_show_term(typ: Type, table: TypeTable) -> EvidenceTerm:
    """The ``Show`` evidence of *typ* for a host's rendering, within no declaration."""
    goal = table.builtin_trait(BuiltinTrait.SHOW, (typ,))
    solved = solve_goal(goal, table, NO_GIVENS)
    assert isinstance(solved, Solved)
    # A closed type has no type variable to imply evidence for.
    term = evidence_term(goal, solved, table, NO_GIVENS, lambda need: need)
    assert term is not None
    return term


def _leaf_evidence(
    goal: TraitType,
    solved: Solved,
    table: TypeTable,
    givens: Givens,
    implied: Callable[[ImpliedEv], EvidenceTerm],
) -> EvidenceTerm:
    if solved.given is not None:
        return GivenEv(solved.given.entry, solved.given.path)
    typ = goal.type_args[0]
    kind = table.builtin_trait_kind(goal)
    if kind is not None and kind.has_members:
        if isinstance(typ, TypeVarType):
            return implied(ImpliedEv(kind, typ.name))
        return _derived(kind, typ, (), table)
    return _decodable_evidence(goal, solved, table, givens)


def _decodable_evidence(
    goal: TraitType, solved: Solved, table: TypeTable, givens: Givens
) -> GivenEv | DecodableEv:
    """Return the descriptor evidence of the ``Decodable`` *goal*, solved as *solved*."""
    if solved.given is not None:
        return GivenEv(solved.given.entry, solved.given.path)
    typ = goal.type_args[0]
    leaves = []
    for name in type_var_leaves(typ):
        leaf = solve_goal(replace(goal, type_args=(TypeVarType(name),)), table, givens)
        assert isinstance(leaf, Solved) and leaf.given is not None
        leaves.append(GivenEv(leaf.given.entry, leaf.given.path))
    return DecodableEv(typ, tuple(leaves))
