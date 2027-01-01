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
  variables it mentions, whose descriptors or terms ``args`` supply, alias arguments included.
- :class:`TermEv` is a type term, a template over the type variables of a type, whose terms
  ``args`` supply, alias arguments included; a type descriptor supplies
  a term too.
- :class:`DerivedEv` is the derived behaviour of a builtin trait with members, on a type
  no instance matches, composed from the evidence of its parts (a ``Show``'s: that of each
  type variable; a ``Parse``'s: the type's descriptor); a ``Show``'s *plan* names the
  instances and arguments the values within it use. A rendering at a closed type takes
  ``Show`` evidence only where custom instances apply.
- A ``Parse`` value reads its type in the derived way where its own ``parse`` fails or is
  absent: what it reads is a :class:`ParseReadingEv`. That reading uses the ``Parse`` of the
  types within, found by solving their goals, so a flat :class:`ParseGroupEv` holds one
  :class:`ParseDefinitionEv` per exact type reached, referring to the others by type. A value
  not given is a :class:`ParseEntryEv`, referred to by :class:`ParseRefEv`. Terms hold no
  cycles.
- :class:`ExplicitEv` is the value of an explicit ``::{…}`` entry, named by its node.
- :class:`InstanceEv` is the trait value of an instance, resolved implicitly or named as a
  value: the instance's declaration and the evidence it takes, one term per
  evidence-taking context entry, then one per hidden entry.
"""

from __future__ import annotations

import enum
from collections import deque
from collections.abc import (
    Callable,
    Collection,
    Container,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from functools import partial
from itertools import chain

from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.ir.parse_plans import ParseNode
from agnette.agl.ir.show_plans import ShowPlan
from agnette.agl.semantics.instances import match_head
from agnette.agl.semantics.parse_plans import ParseStructure, parse_structure, prune_structures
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
    Unsolved,
    given_oracle,
    givens_of,
    implied_for,
    matches_goal,
    solve_goal,
    type_var_leaves,
)
from agnette.agl.semantics.type_table import (
    DependsOnGrown,
    InstanceDef,
    TypeTable,
    mentions_grown,
)
from agnette.agl.semantics.types import (
    InternedTypeId,
    TraitType,
    Type,
    TypePool,
    TypeVarType,
    free_type_vars,
    same_identity,
)

__all__ = [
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
    "ParseDefinitionEv",
    "ParseEntryEv",
    "ParseGroupEv",
    "ParseReadingEv",
    "ParseRefEv",
    "NeedKind",
    "ReadingRequest",
    "Request",
    "TermEv",
    "TermRequest",
    "TraitRequest",
    "TypeNeed",
    "UnboundedComponent",
    "UnmetComponent",
    "UnmetContext",
    "UnmetNeed",
    "Unreadable",
    "UnreadableType",
    "complete_instance",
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
    "reading_sites",
    "reads_by_parts",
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
    """A type's descriptor, composed from its type-variable leaves' evidence *args*."""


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
class ParseRefEv:
    """The ``Parse`` value of the definition of *type*, exact in its aliases: the one that
    completes the value of the instance declared at *instance*, or the derived one for ``None``.
    """

    type: Type
    instance: int | None = None

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, ParseRefEv)
            and self.instance == other.instance
            and same_identity(self.type, other.type)
        )

    def __hash__(self) -> int:
        return hash((self.type, self.instance))


@dataclass(frozen=True, slots=True, eq=False)
class ParseReadingEv(_TypedEv):
    """What a ``Parse`` value of *type* reads: the descriptor evidence of its derived reading
    as *args*, empty where the type is not known to be ``Decodable``, with the definition of
    *type* in the same group. A *derived* value has no other reading.
    """

    derived: bool = field(default=False, kw_only=True)

    def _key(self) -> tuple[object, ...]:
        return (type(self), self.args, self.derived)


@dataclass(frozen=True, slots=True)
class ParseEntryEv:
    """The ``Parse`` value of the instance term *value*, or the derived one for ``None``,
    completed to read *reading*.

    Where it does not *read_strings*, a string nested at its type is not read by it: the
    derived value of a type with neither ``Parse`` nor ``Show`` instance of its own.
    """

    value: InstanceEv | None
    reading: ParseReadingEv
    reads_strings: bool = True


@dataclass(frozen=True, slots=True, eq=False)
class ParseDefinitionEv:
    """What is read at *type*: the *node* of its derived reading, whose indices are those of
    *refs*; where the type is a slot, its ``Parse`` *value* and descriptor evidence.
    """

    type: Type
    node: ParseNode | None = None
    refs: tuple[Type, ...] = ()
    value: GivenEv | ImpliedEv | ParseEntryEv | None = None
    decodable: GivenEv | DecodableEv | None = None

    def _key(self) -> tuple[object, ...]:
        return (self.node, self.value, self.decodable)

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, ParseDefinitionEv)
            and self._key() == other._key()
            and len(self.refs) == len(other.refs)
            and all(map(same_identity, (self.type, *self.refs), (other.type, *other.refs)))
        )


@dataclass(frozen=True, slots=True)
class ParseGroupEv:
    """*root* with the *definitions* it refers to, one per exact type.

    A definition is evaluated only when read, so definitions may refer to each other.
    """

    definitions: tuple[ParseDefinitionEv, ...]
    root: EvidenceTerm


@dataclass(frozen=True, slots=True)
class UnboundedComponent:
    """The type *owner* nests itself at ever larger arguments, and there reaches *instance*,
    which needs *needed* for unboundedly many types.
    """

    instance: InstanceDef
    needed: str
    owner: Type


@dataclass(frozen=True, slots=True)
class UnmetComponent:
    """A component at *path* of the type *owner*, whose ``Parse`` goal *goal* fails as
    *failure*.
    """

    goal: TraitType
    failure: Unsolved
    path: str
    owner: Type


@dataclass(frozen=True, slots=True)
class UnmetNeed:
    """A hidden entry for the ``Decodable`` type parameter *type_var*, which asks for the
    ``Parse`` goal *goal*, failing as *failure*.
    """

    goal: TraitType
    failure: Unsolved
    type_var: str


@dataclass(frozen=True, slots=True)
class UnmetContext:
    """An instance context goal that cannot be solved while planning evidence."""

    goal: TraitType
    failure: Unsolved


Unreadable = UnboundedComponent | UnmetComponent | UnmetContext | UnmetNeed


class UnreadableType(Exception):
    """Evidence asks for a reading that *component* makes impossible."""

    def __init__(self, component: Unreadable) -> None:
        super().__init__(component)
        self.component = component


EvidenceTerm = (
    GivenEv
    | ImpliedEv
    | DecodableEv
    | TermEv
    | DerivedEv
    | ExplicitEv
    | InstanceEv
    | ParseRefEv
    | ParseReadingEv
    | ParseEntryEv
    | ParseDefinitionEv
    | ParseGroupEv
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
    """Host trait evidence, including the optional payload's fallback parser."""

    parse: HostTerm | None = None
    complete: HostTerm | None = None
    payload_parse: HostTerm | None = None

    def entries(self) -> tuple[HostTerm, ...]:
        """The entries it has."""
        return tuple(
            entry for entry in (self.parse, self.complete, self.payload_parse) if entry is not None
        )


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
        case DecodableEv() | TermEv() | DerivedEv() | InstanceEv() | ParseReadingEv():
            return term.args
        case ParseEntryEv(value=value, reading=reading):
            return (reading,) if value is None else (reading, value)
        case ParseDefinitionEv(value=value, decodable=decodable):
            return tuple(part for part in (value, decodable) if part is not None)
        case ParseGroupEv(definitions=definitions, root=root):
            return (*definitions, root)
        case _:
            return ()


def member_implied(
    own_type_params: Sequence[str], constraints: Sequence[ConstraintSpec], table: TypeTable
) -> tuple[ImpliedEv, ...]:
    """The hidden entries of a trait member with *own_type_params* under *constraints*.

    Instances written later may need them, so they are fixed: every kind implied for each,
    but no ``Parse`` that *constraints* provide.
    """
    oracle = given_oracle(givens_of(constraints, table), table)
    return tuple(
        ImpliedEv(kind, name)
        for name in own_type_params
        for kind in _NEED_KINDS
        if isinstance(kind, TypeNeed)
        or implied_for(kind, TypeVarType(name), oracle)
        and not (kind is BuiltinTrait.PARSE and oracle(TypeVarType(name), kind))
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


def is_closed(term: EvidenceTerm, open_refs: Container[ParseRefEv] = ()) -> bool:
    """Whether *term* reads no evidence parameter, explicit entry or entry of *open_refs*.

    Such a term denotes one value everywhere.
    """
    return not any(
        isinstance(node, (GivenEv, ImpliedEv, ExplicitEv))
        or (isinstance(node, ParseRefEv) and node in open_refs)
        for node in walk_evidence((term,))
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
        if (reads := frozenset(chain.from_iterable(map(_evaluated_instances, terms))))
    }


def _evaluated_instances(term: EvidenceTerm) -> Iterator[int]:
    """Yield the declarations of the instances that building *term* uses.

    What a ``Parse`` value reads is evaluated only when it reads: of a group, building takes
    the root and the values that it and their contexts refer to.
    """
    values: dict[ParseRefEv, InstanceEv | None] = {}
    if isinstance(term, ParseGroupEv):
        values = {
            ParseRefEv(definition.type, None if value is None else value.decl): value
            for definition in term.definitions
            if isinstance(entry := definition.value, ParseEntryEv)
            for value in (entry.value,)
        }
        term = term.root
    pending = [term]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        match current:
            case ParseRefEv():
                if (value := values[current]) is not None:
                    pending.append(value)
            case InstanceEv():
                yield current.decl
                pending.extend(current.args)
            case DerivedEv():
                if current.plan is not None:
                    yield from current.plan.instances
                pending.extend(current.args)
            case _:
                pass


def reads_by_parts(term: EvidenceTerm) -> bool:
    """Whether the ``Parse`` or ``Complete`` evidence *term* uses an instance, or reads some
    component by its own value.
    """
    return any(instance_decls((term,))) or any(
        isinstance(node, ParseDefinitionEv) and node.node is not None
        for node in walk_evidence((term,))
    )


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
    """Return what the hidden entry *need* of a declaration used at *type_args* asks for.

    Raises :class:`UnreadableType` where it is a ``Parse`` that *type_args* have not.
    """
    typ = type_args[need.type_var]
    if isinstance(need.kind, TypeNeed):
        return TermRequest(typ)
    goal = table.builtin_trait(need.kind, (typ,))
    solved = solve_goal(goal, table, givens)
    if not isinstance(solved, Solved):  # a ``Parse``: every type has the other kinds
        raise UnreadableType(UnmetComponent(goal, solved, "", typ))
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
            for name in type_var_leaves(request.type, alias_args=True)
            if _decodable_given(name, table, givens) is None
        )
    goal, solved = request.goal, request.solved
    if solved.given is not None or _composed(solved):
        return ()
    typ = goal.type_args[0]
    kind = table.builtin_trait_kind(goal)
    if kind is BuiltinTrait.DECODABLE:
        return tuple(
            ImpliedEv(TypeNeed.TERM, name)
            for name in type_var_leaves(typ, alias_args=True)
            if _decodable_given(name, table, givens) is None
        )
    if kind is not None and kind.implied and isinstance(typ, TypeVarType):
        return (ImpliedEv(kind, typ.name),)
    return ()


#: A goal and the givens it is solved under, aliases included.
type _Key = tuple[tuple[object, ...], TraitType | InternedTypeId]


@dataclass(slots=True)
class _Frame:
    """A solved goal whose evidence is being composed from that of its parts.

    A *local* one refers to definitions of its group.
    """

    goal: TraitType
    solved: Solved
    key: _Key
    parts: Iterator[PartRequest]
    args: list[EvidenceTerm]
    local: bool = False


class EvidenceBuilder:
    """Builds the evidence of requests, *implied* giving each instance's hidden entries.

    An instance is its declaration applied to the evidence of its context goals, then of its
    hidden entries. A given solves the goal by itself. A derived ``Decodable`` is the type's
    descriptor, built from the givens that supply each of its type-variable leaves. A derived
    trait with members is a :class:`DerivedEv` over the evidence of the parts of its
    derivation, and on a bare type variable an :class:`ImpliedEv`. A term is composed from
    those of its type variables, a bare one's being its variable's evidence itself. A
    ``Parse`` value not given is that of a definition of a :class:`ParseGroupEv`, which the
    group's root and definitions refer to by :class:`ParseRefEv`. Equal goals under equal
    givens share one term, so evidence is a DAG and never unfolds into a tree.

    Raises :class:`UnreadableType` where a type to be read has a component no ``Parse``
    reads, or needs an instance for unboundedly many types.
    """

    def __init__(self, table: TypeTable, implied: Mapping[int, tuple[ImpliedEv, ...]]) -> None:
        self._table = table
        self._implied = implied
        #: The types whose show plans' evidence is being built.
        self._planning: set[tuple[tuple[object, ...], object]] = set()
        self._types = TypePool()
        self._terms: dict[_Key, EvidenceTerm] = {}
        self._readings: dict[tuple[tuple[object, ...], object], EvidenceTerm] = {}
        self._parse_groups: dict[_Key, tuple[Solved, EvidenceTerm]] = {}

    @property
    def table(self) -> TypeTable:
        """The types the builder's goals are solved against."""
        return self._table

    def build(self, request: Request, givens: Givens) -> EvidenceTerm:
        """Return the evidence for *request*, which takes some, under *givens*."""
        if isinstance(request, TermRequest):
            return self._type_term(request.type, givens)
        if isinstance(request, ReadingRequest):
            key = context_key(givens, self._types), self._types.exact_key(request.type)
            if key not in self._readings:
                group = _Group(self, givens)
                self._readings[key] = group.close(
                    lambda: group.reading(request.type, _Origin(request.type))
                )
            return self._readings[key]
        term = self.term(request.goal, request.solved, givens)
        assert term is not None
        return term

    def _type_term(self, typ: Type, givens: Givens) -> EvidenceTerm:
        def leaf(name: str) -> EvidenceTerm:
            given = _decodable_given(name, self._table, givens)
            return given or ImpliedEv(TypeNeed.TERM, name)

        if isinstance(typ, TypeVarType) and not typ.aliases:
            return leaf(typ.name)
        return TermEv(typ, tuple(leaf(name) for name in type_var_leaves(typ, alias_args=True)))

    def term(self, goal: TraitType, solved: Solved, givens: Givens) -> EvidenceTerm | None:
        """Return the evidence for *goal*, solved as *solved* under *givens*; ``None`` if erased."""
        if not takes_evidence(goal, self._table):
            return None
        cacheable = self._table.builtin_trait_kind(goal) is BuiltinTrait.PARSE
        key = self._key(goal, givens)
        cached = self._parse_groups.get(key) if cacheable else None
        if cached is not None and cached[0] == solved:
            return cached[1]
        group = _Group(self, givens)
        result = group.close(lambda: group.term(goal, solved, _Origin(goal.type_args[0])))
        if cacheable:
            self._parse_groups[key] = (solved, result)
        return result

    def _key(self, goal: TraitType, givens: Givens) -> _Key:
        return context_key(givens, self._types), self._types.exact_key(goal)

    def _combine(self, frame: _Frame, givens: Givens) -> EvidenceTerm:
        args = tuple(frame.args)
        instance = frame.solved.instance
        if instance is not None:
            return InstanceEv(instance.instance.decl_node_id, args)
        kind = self._table.builtin_trait_kind(frame.goal)
        assert kind is not None
        return self._derived(kind, frame.goal.type_args[0], args, givens)

    def _leaf(self, goal: TraitType, solved: Solved, givens: Givens) -> EvidenceTerm:
        if solved.given is not None:
            return GivenEv(solved.given.entry, solved.given.path)
        if isinstance(goal.type_args[0], TypeVarType) and (
            needs := leaf_needs(TraitRequest(goal, solved), self._table, givens)
        ):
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
            for goal, _ in use.context:  # ``Show`` or ``Complete``: each takes evidence
                typ = goal.type_args[0]
                solved = solve_goal(goal, self._table, givens)
                if isinstance(solved, Unsolved):
                    raise UnreadableType(UnmetContext(goal, solved))
                if (
                    self._table.builtin_trait_kind(goal) is BuiltinTrait.SHOW
                    and solved.given is None
                ):
                    found.append((typ, None))
                else:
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
        if kind is not BuiltinTrait.SHOW:
            return DerivedEv(typ, args, trait=kind)

        def component_given(component: Type) -> Request | None:
            goal = self._table.builtin_trait(BuiltinTrait.SHOW, (component,))
            solved = solve_goal(goal, self._table, givens)
            if isinstance(solved, Solved) and solved.given is not None:
                return TraitRequest(goal, solved)
            return None

        has_given = any(
            self._table.builtin_trait_kind(entry.trait) in (None, BuiltinTrait.SHOW)
            for entry in givens.entries
        )
        if not has_given and not analyze_show(typ, self._table).custom:
            return DerivedEv(typ, args, trait=kind)
        plan, requests = show_plan(
            typ, self._table, self.show_context(givens), component_given if has_given else None
        )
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


@dataclass(frozen=True, slots=True)
class _Origin:
    """Where a type is met: at *path* of the type *owner*."""

    owner: Type
    path: str = ""

    def below(self, path: str) -> _Origin:
        return _Origin(self.owner, self.path + path)


@dataclass(slots=True)
class _Definition:
    """A definition being collected."""

    type: Type
    node: ParseNode | None = None
    refs: tuple[object, ...] = ()
    value: GivenEv | ImpliedEv | ParseEntryEv | None = None
    decodable: GivenEv | DecodableEv | None = None
    #: Whether the value and the structure have been asked for.
    valued: bool = False
    structured: bool = False


class _Group:
    """The definitions one evidence term refers to, completed from a worklist, so that no
    depth of types recurses.
    """

    def __init__(self, builder: EvidenceBuilder, givens: Givens) -> None:
        self._builder = builder
        self._table = builder._table
        self._givens = givens
        self._pool = TypePool()
        self._definitions: dict[object, _Definition] = {}
        self._pending: deque[Callable[[], None]] = deque()
        #: The terms referring to this group's definitions, by goal.
        self._local: dict[_Key, EvidenceTerm] = {}
        self._slots: dict[object, bool] = {}
        #: The instances the group's terms use.
        self.uses: list[InstanceUse] = []
        #: The hidden ``Parse`` entries the group's readings read; an insertion-ordered set.
        self.reads: dict[ImpliedEv, None] = {}

    def close(self, root: Callable[[], EvidenceTerm]) -> EvidenceTerm:
        """Return *root*'s term, grouped with the definitions it refers to."""
        term = root()
        while self._pending:
            self._pending.popleft()()
        if not self._definitions:
            return term
        structures = prune_structures(
            {key: (found.node, found.refs) for key, found in self._definitions.items()}
        )
        definitions = []
        for key, found in self._definitions.items():
            node, refs = structures[key]
            types = tuple(self._definitions[ref].type for ref in refs)
            definitions.append(
                ParseDefinitionEv(found.type, node, types, found.value, found.decodable)
            )
        return ParseGroupEv(tuple(definitions), term)

    def term(self, goal: TraitType, solved: Solved, origin: _Origin) -> EvidenceTerm:
        """Return the term of *goal*, met at *origin*."""
        if self._is_parse(goal):
            return self._value(goal, solved, origin)
        return self._compose(goal, solved)

    def reading(
        self, typ: Type, origin: _Origin, *, derived: bool = False, decodable: bool = False
    ) -> ParseReadingEv:
        """Return what a ``Parse`` value of *typ*, met at *origin*, reads; *decodable* says the
        type is known to be.
        """
        described = self._descriptor(typ, known=decodable)
        if described is None:
            return ParseReadingEv(typ, derived=derived)
        self._structure_later(self._definition(typ), origin)
        return ParseReadingEv(typ, (described,), derived=derived)

    def _is_parse(self, goal: TraitType) -> bool:
        return self._table.builtin_trait_kind(goal) is BuiltinTrait.PARSE

    def _definition(self, typ: Type) -> _Definition:
        key = self._pool.exact_key(typ)
        if (definition := self._definitions.get(key)) is None:
            definition = self._definitions[key] = _Definition(typ)
        return definition

    def _descriptor(self, typ: Type, *, known: bool) -> GivenEv | DecodableEv | None:
        """The descriptor evidence of *typ*, or ``None`` where it is not ``Decodable``."""
        if known and not free_type_vars(typ, alias_args=True):
            return DecodableEv(typ)
        goal = self._table.builtin_trait(BuiltinTrait.DECODABLE, (typ,))
        solved = solve_goal(goal, self._table, self._givens)
        if not isinstance(solved, Solved):
            return None
        return _decodable_evidence(goal, solved, self._table, self._givens)

    def _structure_later(self, definition: _Definition, origin: _Origin) -> None:
        if not definition.structured:
            definition.structured = True
            self._pending.append(partial(self._structure, definition, origin))

    def _structure(self, definition: _Definition, origin: _Origin) -> None:
        """Complete the structure of *definition* and ask for what it refers to."""
        try:
            structure = self._parse_structure(definition.type)
        except DependsOnGrown as error:
            raise UnreadableType(
                UnboundedComponent(error.instance, "its type arguments", origin.owner)
            ) from error
        definition.node = structure.node
        definition.refs = tuple(self._pool.exact_key(ref.type) for ref in structure.refs)
        for ref in structure.refs:
            met = origin.below(ref.path)
            component = self._definition(ref.type)
            if not ref.slot:
                self._structure_later(component, met)
                continue
            required = self._table.builtin_trait(BuiltinTrait.PARSE, (ref.type,))
            solved = solve_goal(required, self._table, self._givens)
            if mentions_grown(ref.type):
                self._check_bounded(required, solved, met.owner)
            if not isinstance(solved, Solved):
                raise UnreadableType(UnmetComponent(required, solved, met.path, met.owner))
            self._value(required, solved, met, component=True)
            component.decodable = self._descriptor(ref.type, known=True)

    def _check_bounded(self, goal: TraitType, solved: Solved | Unsolved, owner: Type) -> None:
        """Refuse the instance of *goal*, met within a growing type and solved as *solved*,
        that needs evidence for the growing arguments: it would need it for unboundedly many
        types. Where none was chosen, any candidate is.
        """
        chosen: Iterable[InstanceDef]
        if isinstance(solved, Unsolved):
            chosen = self._table.instances_matching(goal.decl_id, goal.type_args[0])
        else:
            chosen = () if solved.instance is None else (solved.instance.instance,)
        for instance in chosen:
            bindings = match_head(instance.head, instance.type_params, goal)
            if bindings is None:
                continue
            grown = {name for name, typ in bindings.items() if mentions_grown(typ)}
            needed = chain(
                (
                    f"'{constraint.trait!r}'"
                    for constraint in instance.context
                    if not grown.isdisjoint(free_type_vars(constraint.trait))
                ),
                (
                    self._describe_need(need)
                    for need in self._builder._implied.get(instance.decl_node_id, ())
                    if need.type_var in grown
                ),
            )
            if (first := next(needed, None)) is not None:
                raise UnreadableType(UnboundedComponent(instance, first, owner))

    def _describe_need(self, need: ImpliedEv) -> str:
        """What the hidden entry *need* asks for, as messages name it."""
        if isinstance(need.kind, TypeNeed):
            return f"the run-time type of '{need.type_var}'"
        goal = self._table.builtin_trait(need.kind, (TypeVarType(need.type_var),))
        return f"'{goal!r}'"

    def _parse_structure(self, typ: Type) -> ParseStructure:
        """The structure of *typ*'s derived reading: a slot is a type that a ``Parse`` given
        or instance, or a ``Show`` instance, matches.
        """
        table, givens = self._table, self._givens
        shown = table.has_instances(BuiltinTrait.SHOW)
        if not (shown or table.has_instances(BuiltinTrait.PARSE) or givens.entries):
            return ParseStructure(None, ())

        def is_slot(component: Type) -> bool:
            key = self._pool.exact_key(component)
            if (found := self._slots.get(key)) is None:
                parse = table.builtin_trait(BuiltinTrait.PARSE, (component,))
                found = self._slots[key] = (
                    matches_goal(parse, table, givens)
                    or (
                        isinstance(component, TypeVarType)
                        and implied_for(BuiltinTrait.PARSE, component, given_oracle(givens, table))
                    )
                    or self._is_shown(component)
                )
            return found

        def is_given(component: Type) -> bool:
            if not givens.entries:
                return False
            parse = table.builtin_trait(BuiltinTrait.PARSE, (component,))
            solved = solve_goal(parse, table, givens)
            return isinstance(solved, Solved) and solved.given is not None

        def structure() -> ParseStructure:
            return parse_structure(typ, table, is_slot, is_given)

        return structure() if givens.entries else table.cached_parse_structure(typ, structure)

    def _is_shown(self, typ: Type) -> bool:
        """Whether a ``Show`` instance matches *typ*."""
        table = self._table
        return table.has_instances(BuiltinTrait.SHOW) and matches_goal(
            table.builtin_trait(BuiltinTrait.SHOW, (typ,)), table, NO_GIVENS
        )

    def _value(
        self, goal: TraitType, solved: Solved, origin: _Origin, *, component: bool = False
    ) -> GivenEv | ImpliedEv | ParseRefEv:
        """Return the ``Parse`` value of *goal*, asking for that of its definition where
        neither given nor hidden evidence. A *component* of a type read is a slot,
        ``Decodable`` with it.
        """
        typ = goal.type_args[0]
        use = solved.instance
        received: GivenEv | ImpliedEv | None = None
        if solved.given is not None:
            received = GivenEv(solved.given.entry, solved.given.path)
        elif use is None and isinstance(typ, TypeVarType):
            received = ImpliedEv(BuiltinTrait.PARSE, typ.name)
            self.reads[received] = None
        if received is not None:
            if component:
                self._definition(typ).value = received
            return received
        definition = self._definition(typ)
        if not definition.valued:
            definition.valued = True
            self._pending.append(partial(self._entry, definition, use, origin, component))
        return ParseRefEv(typ, None if use is None else use.instance.decl_node_id)

    def _entry(
        self, definition: _Definition, use: InstanceUse | None, origin: _Origin, decodable: bool
    ) -> None:
        """Complete the ``Parse`` value of *definition*, that of the instance *use* or derived."""
        typ = definition.type
        value = None
        if use is not None:
            goal = self._table.builtin_trait(BuiltinTrait.PARSE, (typ,))
            term = self._compose(goal, Solved(None, instance=use))
            assert isinstance(term, InstanceEv)
            value = term
        reading = self.reading(typ, origin, derived=value is None, decodable=decodable)
        definition.value = ParseEntryEv(value, reading, value is not None or self._is_shown(typ))

    def _compose(self, goal: TraitType, solved: Solved) -> EvidenceTerm:
        """Return the term of *goal*, which is no ``Parse`` value unless the instance's own."""
        builder, givens = self._builder, self._givens
        key = builder._key(goal, givens)
        if (known := self._local.get(key) or builder._terms.get(key)) is not None:
            return known
        if not _composed(solved):
            leaf = builder._terms[key] = builder._leaf(goal, solved, givens)
            return leaf
        pending = [self._frame(goal, solved, key)]
        while True:
            frame = pending[-1]
            for part in frame.parts:
                if isinstance(part, TermRequest):
                    frame.args.append(builder._type_term(part.type, givens))
                    continue
                required, result = part.goal, part.solved
                if self._is_parse(required):
                    # A context's goal starts its own type: paths are relative to it.
                    value = self._value(required, result, _Origin(required.type_args[0]))
                    frame.args.append(value)
                    frame.local |= isinstance(value, ParseRefEv)
                    continue
                part_key = builder._key(required, givens)
                if (known := self._local.get(part_key)) is not None:
                    frame.args.append(known)
                    frame.local = True
                elif (known := builder._terms.get(part_key)) is not None:
                    frame.args.append(known)
                elif not _composed(result):
                    leaf = builder._terms[part_key] = builder._leaf(required, result, givens)
                    frame.args.append(leaf)
                else:
                    pending.append(self._frame(required, result, part_key))
                    break
            else:
                pending.pop()
                term = builder._combine(frame, givens)
                (self._local if frame.local else builder._terms)[frame.key] = term
                if not pending:
                    return term
                pending[-1].args.append(term)
                pending[-1].local |= frame.local

    def _frame(self, goal: TraitType, solved: Solved, key: _Key) -> _Frame:
        context, instance = goal_parts(solved, self._table)
        parts: list[PartRequest] = [TraitRequest(*part) for part in context]
        if instance is not None:
            self.uses.append(instance)
            type_args = dict(instance.type_args)
            parts.extend(
                implied_request(need, type_args, self._table, self._givens)
                for need in self._builder._implied.get(instance.instance.decl_node_id, ())
            )
        return _Frame(goal, solved, key, iter(parts), [])


def reading_sites(
    request: TraitRequest | ReadingRequest, table: TypeTable, givens: Givens
) -> tuple[Sequence[InstanceUse], Collection[ImpliedEv]]:
    """The instance uses that the evidence of the reading *request* asks for reaches, whose
    hidden entries its caller builds, and the hidden ``Parse`` entries it reads.

    Building the evidence raises what makes the reading impossible.
    """
    group = _Group(EvidenceBuilder(table, {}), givens)

    def root() -> EvidenceTerm:
        if isinstance(request, ReadingRequest):
            return group.reading(request.type, _Origin(request.type))
        return group.term(request.goal, request.solved, _Origin(request.goal.type_args[0]))

    try:
        group.close(root)
    except (UnreadableType, UnboundedShow):
        pass
    return group.uses, group.reads


def complete_instance(
    decl: int, context: Sequence[EvidenceTerm], target: EvidenceTerm
) -> ParseGroupEv:
    """The value of the instance declared at *decl*, given *context*, completed to read
    *target*, with the definitions of both.
    """
    pool = TypePool()
    definitions: dict[object, ParseDefinitionEv] = {}

    def root_of(term: EvidenceTerm) -> EvidenceTerm:
        if not isinstance(term, ParseGroupEv):
            return term
        for definition in term.definitions:
            key = pool.exact_key(definition.type)
            if (known := definitions.get(key)) is None or known.value is None:
                definitions[key] = definition
        return term.root

    args = tuple(map(root_of, context))
    reading = root_of(target)
    assert isinstance(reading, ParseReadingEv)
    return ParseGroupEv(tuple(definitions.values()), ParseEntryEv(InstanceEv(decl, args), reading))


def _decodable_evidence(
    goal: TraitType, solved: Solved, table: TypeTable, givens: Givens
) -> GivenEv | DecodableEv:
    """Return the descriptor evidence of the ``Decodable`` *goal*, solved as *solved*."""
    if solved.given is not None:
        return GivenEv(solved.given.entry, solved.given.path)
    typ = goal.type_args[0]
    leaves = []
    for name in type_var_leaves(typ, alias_args=True):
        leaves.append(_decodable_given(name, table, givens) or ImpliedEv(TypeNeed.TERM, name))
    return DecodableEv(typ, tuple(leaves))
