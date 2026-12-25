"""Evidence terms: what a solved trait goal passes to the function that needs it.

A function with a trait in its constraint block takes one implicit leading argument per
*non-erased* entry, in block order (``Eq``/``Hashable`` are derived and erased). The
checker records, per occurrence node, a :data:`Request` for each of the callee's non-erased
entries, and :class:`EvidenceBuilder` turns each into an :data:`EvidenceTerm`; lowering
turns the terms into operands.

- :class:`GivenEv` is evidence the enclosing declaration received: a constraint entry,
  reached through ``path`` through ``TraitDef.supertraits``.
- :class:`ImpliedEv` is evidence the enclosing code received without a written entry, for a
  type parameter: an implied trait's behaviour, or its type term. Hidden entries follow the
  written ones, in the order of :func:`implied_order`: those of a function or a contextual
  instance; of a trait member, which takes those of :func:`member_implied`; or of a trait,
  whose values hold them for its default bodies and arguments.
- :class:`DecodableEv` is a type descriptor: the closed *type*, or a template over the type
  variables it mentions, whose descriptors ``args`` supply (one per variable of
  :func:`type_var_leaves`).
- :class:`TermEv` is a type term, a template over the type variables of a type, whose terms
  ``args`` supply (one per variable of :func:`type_var_leaves`); a type descriptor supplies
  a term too.
- :class:`DerivedEv` is the derived behaviour of a builtin trait with members, on a type
  no instance matches, composed from the evidence of its parts (a ``Show``'s: that of each
  type variable; a ``Parse``'s: the type's descriptor); a ``Show``'s *plan* names the
  instances and arguments the values within it use.
- A ``Parse`` value reads its type in the derived way where its own ``parse`` fails. An
  instance's value is told what it reads by a :class:`ParseTargetEv`, the value of a generic
  one by a :class:`CompletedParseEv`.
- :class:`ExplicitEv` is the value of an explicit ``::{…}`` entry, named by its node.
- :class:`InstanceEv` is the trait value of an instance, resolved implicitly or named as a
  value: the instance's declaration and the evidence it takes, one term per
  evidence-taking context entry, then one per hidden entry.
"""

from __future__ import annotations

import enum
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace

from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.ir.show_plans import ShowPlan
from agnette.agl.semantics.show_plans import (
    ShowContext,
    UnboundedShow,
    analyze_show,
    marker_plan,
    show_plan,
)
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
from agnette.agl.semantics.types import (
    InternedTypeId,
    TraitType,
    Type,
    TypePool,
    TypeVarType,
    same_identity,
)

__all__ = [
    "CompletedParseEv",
    "DecodableEv",
    "DerivedEv",
    "EvidenceBuilder",
    "EvidenceTerm",
    "ExplicitEv",
    "GivenEv",
    "HostEvidenceTerms",
    "HostTerm",
    "ImpliedEv",
    "InstanceEv",
    "ParseTargetEv",
    "NeedKind",
    "ReadingRequest",
    "Request",
    "TermEv",
    "TermRequest",
    "TraitRequest",
    "TypeNeed",
    "context_key",
    "evidence_entries",
    "evidence_reads",
    "goal_parts",
    "host_show_term",
    "implied_order",
    "implied_request",
    "instance_decls",
    "instance_reads",
    "renders_custom",
    "instance_terms",
    "is_closed",
    "leaf_needs",
    "member_implied",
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
    """The trait value of the instance declared at *decl*, given evidence *args*."""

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


def member_implied(own_type_params: Sequence[str]) -> tuple[ImpliedEv, ...]:
    """The hidden entries of a trait member with *own_type_params*.

    Instances written later may need them, so they are fixed: every implied kind of each.
    """
    return tuple(
        ImpliedEv(kind, name)
        for name in own_type_params
        for kind in _NEED_KINDS
        if isinstance(kind, TypeNeed) or kind.implied
    )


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


def goal_parts(
    solved: Solved, table: TypeTable
) -> tuple[tuple[tuple[TraitType, Solved], ...], InstanceUse | None]:
    """Return what the evidence of *solved* is built from.

    These are the evidence-taking context goals of its instance, or parts of its derivation,
    and the instance, whose hidden entries (:func:`implied_request`) follow them.
    """
    instance = solved.instance
    parts = solved.derived if instance is None else instance.context
    return tuple(part for part in parts if takes_evidence(part[0], table)), instance


@dataclass(frozen=True, slots=True)
class TraitRequest:
    """A request for the evidence of *goal*, solved as *solved*."""

    goal: TraitType
    solved: Solved


@dataclass(frozen=True, slots=True)
class TermRequest:
    """A request for the term of *type*."""

    type: Type


@dataclass(frozen=True, slots=True)
class ReadingRequest:
    """A request for what a ``Parse`` value of *type* reads."""

    type: Type


#: What a part of evidence, or a hidden entry, asks for.
type PartRequest = TraitRequest | TermRequest
#: What an evidence entry asks for.
type Request = PartRequest | ReadingRequest


def implied_request(
    need: ImpliedEv, type_args: Mapping[str, Type], table: TypeTable, givens: Givens
) -> PartRequest:
    """Return what the hidden entry *need* of a declaration used at *type_args* asks for."""
    typ = type_args[need.type_var]
    if isinstance(need.kind, TypeNeed):
        return TermRequest(typ)
    goal = table.builtin_trait(need.kind, (typ,))
    solved = solve_goal(goal, table, givens)
    assert isinstance(solved, Solved)  # every type has an implied trait
    return TraitRequest(goal, solved)


def _decodable_given(type_var: str, table: TypeTable, givens: Givens) -> GivenEv | None:
    """The given that makes *type_var* ``Decodable``, if any; its descriptor has its term."""
    goal = table.builtin_trait(BuiltinTrait.DECODABLE, (TypeVarType(type_var),))
    solved = solve_goal(goal, table, givens)
    if isinstance(solved, Solved) and solved.given is not None:
        return GivenEv(solved.given.entry, solved.given.path)
    return None


def leaf_needs(request: Request, table: TypeTable, givens: Givens) -> tuple[ImpliedEv, ...]:
    """Return the hidden entries that evidence for *request* reads by itself, parts aside.

    A term reads that of each of its type variables no ``Decodable`` given describes; a
    derived trait with members on a bare type variable, that trait's.
    """
    if isinstance(request, ReadingRequest):
        return ()
    if isinstance(request, TermRequest):
        return tuple(
            ImpliedEv(TypeNeed.TERM, name)
            for name in type_var_leaves(request.type)
            if _decodable_given(name, table, givens) is None
        )
    goal, solved = request.goal, request.solved
    if solved.given is not None or _composed(solved):
        return ()
    typ = goal.type_args[0]
    kind = table.builtin_trait_kind(goal)
    if kind is not None and kind.has_members and isinstance(typ, TypeVarType):
        return (ImpliedEv(kind, typ.name),)
    return ()


#: A goal and the givens it is solved under, aliases included.
type _Key = tuple[tuple[object, ...], TraitType | InternedTypeId]


@dataclass(slots=True)
class _Frame:
    goal: TraitType
    solved: Solved
    key: _Key
    parts: Iterator[PartRequest]
    args: list[EvidenceTerm]


class EvidenceBuilder:
    """Builds the evidence of requests, *implied* giving each instance's hidden entries.

    An instance is its declaration applied to the evidence of its context goals, then of its
    hidden entries. A given solves the goal by itself. A derived ``Decodable`` is the type's
    descriptor, built from the givens that supply each of its type-variable leaves. A derived
    trait with members is a :class:`DerivedEv` over the evidence of the parts of its
    derivation, and on a bare type variable an :class:`ImpliedEv`. A term is composed from
    those of its type variables, a bare one's being its variable's evidence itself. Equal
    goals under equal givens share one term, so evidence is a DAG and never unfolds into a
    tree.
    """

    def __init__(self, table: TypeTable, implied: Mapping[int, tuple[ImpliedEv, ...]]) -> None:
        self._table = table
        self._implied = implied
        #: The types whose show plans' evidence is being built.
        self._planning: set[tuple[tuple[object, ...], object]] = set()
        self._types = TypePool()
        self._terms: dict[_Key, EvidenceTerm] = {}

    def build(self, request: Request, givens: Givens) -> EvidenceTerm:
        """Return the evidence for *request*, which takes some, under *givens*."""
        if isinstance(request, TermRequest):
            return self._type_term(request.type, givens)
        if isinstance(request, ReadingRequest):
            return parse_target(request.type, self._table, givens)
        term = self.term(request.goal, request.solved, givens)
        assert term is not None
        return term

    def _type_term(self, typ: Type, givens: Givens) -> EvidenceTerm:
        def leaf(name: str) -> EvidenceTerm:
            given = _decodable_given(name, self._table, givens)
            return given or ImpliedEv(TypeNeed.TERM, name)

        if isinstance(typ, TypeVarType) and not typ.aliases:
            return leaf(typ.name)
        return TermEv(typ, tuple(leaf(name) for name in type_var_leaves(typ)))

    def term(self, goal: TraitType, solved: Solved, givens: Givens) -> EvidenceTerm | None:
        """Return the evidence for *goal*, solved as *solved* under *givens*; ``None`` if erased."""
        if not takes_evidence(goal, self._table):
            return None
        key = self._key(goal, givens)
        if (known := self._terms.get(key)) is not None:
            return known
        if not _composed(solved):
            term = self._terms[key] = self._leaf(goal, solved, givens)
            return term
        pending = [self._frame(goal, solved, key, givens)]
        while True:
            frame = pending[-1]
            for part in frame.parts:
                if isinstance(part, TermRequest):
                    frame.args.append(self._type_term(part.type, givens))
                    continue
                required, result = part.goal, part.solved
                part_key = self._key(required, givens)
                if (known := self._terms.get(part_key)) is not None:
                    frame.args.append(known)
                elif not _composed(result):
                    term = self._terms[part_key] = self._leaf(required, result, givens)
                    frame.args.append(term)
                else:
                    pending.append(self._frame(required, result, part_key, givens))
                    break
            else:
                pending.pop()
                term = self._terms[frame.key] = self._compose(frame, givens)
                if not pending:
                    return term
                pending[-1].args.append(term)

    def _key(self, goal: TraitType, givens: Givens) -> _Key:
        return context_key(givens, self._types), self._types.exact_key(goal)

    def _frame(
        self,
        goal: TraitType,
        solved: Solved,
        key: _Key,
        givens: Givens,
    ) -> _Frame:
        context, instance = goal_parts(solved, self._table)
        parts: list[PartRequest] = [TraitRequest(*part) for part in context]
        if instance is not None:
            type_args = dict(instance.type_args)
            parts.extend(
                implied_request(need, type_args, self._table, givens)
                for need in self._implied.get(instance.instance.decl_node_id, ())
            )
        return _Frame(goal, solved, key, iter(parts), [])

    def _compose(self, frame: _Frame, givens: Givens) -> EvidenceTerm:
        args = tuple(frame.args)
        instance = frame.solved.instance
        if instance is not None:
            return _instance_evidence(frame.goal, instance, args, self._table, givens)
        kind = self._table.builtin_trait_kind(frame.goal)
        assert kind is not None
        return self._derived(kind, frame.goal.type_args[0], args, givens)

    def _leaf(self, goal: TraitType, solved: Solved, givens: Givens) -> EvidenceTerm:
        if solved.given is not None:
            return GivenEv(solved.given.entry, solved.given.path)
        if needs := leaf_needs(TraitRequest(goal, solved), self._table, givens):
            return needs[0]
        typ = goal.type_args[0]
        kind = self._table.builtin_trait_kind(goal)
        if kind is not None and kind.has_members:
            return self._derived(kind, typ, (), givens)
        return _decodable_evidence(goal, solved, self._table, givens)

    def show_context(self, givens: Givens) -> ShowContext[Request]:
        """The evidence entries of an instance use in a show plan built under *givens*."""

        def entries(use: InstanceUse) -> tuple[tuple[Type, Request | None], ...]:
            found: list[tuple[Type, Request | None]] = []
            for goal, _ in use.context:
                if not takes_evidence(goal, self._table):
                    continue
                typ = goal.type_args[0]
                if self._table.builtin_trait_kind(goal) is BuiltinTrait.SHOW:
                    found.append((typ, None))
                    continue
                solved = solve_goal(goal, self._table, givens)
                assert isinstance(solved, Solved)
                found.append((typ, TraitRequest(goal, solved)))
            type_args = dict(use.type_args)
            for need in self._implied.get(use.instance.decl_node_id, ()):
                typ = type_args[need.type_var]
                if need.kind is BuiltinTrait.SHOW:
                    found.append((typ, None))
                else:
                    request = implied_request(need, type_args, self._table, givens)
                    found.append((typ, request))
            return tuple(found)

        return entries

    def _derived(
        self, kind: BuiltinTrait, typ: Type, args: tuple[EvidenceTerm, ...], givens: Givens
    ) -> DerivedEv:
        if kind is not BuiltinTrait.SHOW or not analyze_show(typ, self._table).custom:
            return DerivedEv(typ, args, trait=kind)
        built = show_plan(typ, self._table, self.show_context(givens))
        # Arguments that run no user code leave a type without instances the derived one.
        if built is None or (not built[0].instances and not any(map(renders_custom, args))):
            return DerivedEv(typ, args, trait=kind)
        plan, requests = built
        key = (context_key(givens, self._types), self._types.exact_key(typ))
        if key in self._planning:
            raise UnboundedShow(typ)
        self._planning.add(key)
        try:
            extras = tuple(self.build(request, givens) for request in requests)
        finally:
            self._planning.remove(key)
        return DerivedEv(typ, (*args, *extras), trait=kind, plan=plan)


def host_show_term(
    typ: Type, table: TypeTable, implied: Mapping[int, tuple[ImpliedEv, ...]]
) -> EvidenceTerm:
    """The ``Show`` evidence of *typ* for a host's rendering, within no declaration.

    *implied* gives each instance's hidden entries. A type with no finite plan renders as a
    marker naming it.
    """
    goal = table.builtin_trait(BuiltinTrait.SHOW, (typ,))
    solved = solve_goal(goal, table, NO_GIVENS)
    assert isinstance(solved, Solved)
    try:
        return EvidenceBuilder(table, implied).build(TraitRequest(goal, solved), NO_GIVENS)
    except UnboundedShow:
        return DerivedEv(typ, trait=BuiltinTrait.SHOW, plan=marker_plan(typ))


def context_key(givens: Givens, types: TypePool) -> tuple[object, ...]:
    """A key equal for givens alike in structure and aliases."""
    return tuple((types.exact_key(g.trait), g.entry, g.path) for g in givens.entries)


def _composed(solved: Solved) -> bool:
    """Whether the evidence of *solved* is built from that of other goals."""
    return solved.instance is not None or bool(solved.derived)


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
