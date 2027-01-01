"""The alias chains of one inference region, collected as a graph and then valued.

Structural unification ignores aliases. A *place* is a variable, or a position inside what
flows into one. Constraints only add places, edges and known inflows, a set whatever their
order. The chain of a place is a function of that graph: the one stated for it, else the
closest common ancestor of what flows in, valued source before target.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from typing import NamedTuple, Protocol

from agnette.agl.semantics.types import (
    AliasRef,
    BottomType,
    DecimalType,
    EnumType,
    ExceptionType,
    FunctionType,
    InferenceVarType,
    JsonType,
    RecordType,
    Type,
    alias_declaration,
    chains_convertible,
    chains_identical,
    child_pairs,
    contains_inference_var,
    convertible,
    exact_arguments,
    expand_aliases,
    join_aliases,
    matching_alias_refs,
    prepend_aliases,
    replace_type_children,
    strip_alias_wrappers,
    type_children,
    with_aliases,
)

Chain = tuple[AliasRef, ...]
# The parameters of the function value an offer of its result is made to.
type _Offer = Callable[[], tuple[_Place, ...]]


class Constraint(NamedTuple):
    """One value flowing into one slot, kept to report a chain that does not fit."""

    value: Type
    slot: Type
    token: object
    fill: bool


class Structure(Protocol):
    """What the alias layer asks of structural unification."""

    def fresh(self) -> InferenceVarType: ...

    def solution_of(self, variable: InferenceVarType) -> Type | None: ...

    def structure(self, typ: Type) -> Type: ...

    def solve(
        self, left: Type, right: Type, constraint: Constraint, *, fill: bool = False
    ) -> None: ...

    def widened_args(self, value: Type, slot: Type) -> list[tuple[Type, Type]] | None: ...

    def takes(self, node: Type, index: int) -> bool:
        """Whether child *index* of *node* is, somewhere, what a function takes."""
        ...

    def contravariant(self, node: Type, index: int) -> bool:
        """Whether values flow into child *index* of *node* only, never out of it."""
        ...

    def mismatch(self, constraint: Constraint) -> None: ...


@dataclass(eq=False, slots=True)
class _Place:
    exact: bool = False
    # A parameter of the function type it is part of.
    param: bool = False
    # Its type has exact arguments, as has that of every place a flow joins to it.
    trait: bool = False
    # The chain stated for it: by a type it is part of, a type argument or a trait argument.
    stated: Chain | None = None
    # Stated by a written type or a type argument, which no sibling value decides.
    written: bool = False
    # The chain is a value's own and states nothing, as outside its trait arguments, also
    # where the place is found exact only later: with ``f[U](a: Tr[U], b: Tr[U])``,
    # ``f(wrap(names), wrap(texts))`` joins an ``array[Name]`` and an ``array[text]``.
    known: bool = False
    # An aliased result of a written function type, which the functions given for it take
    # too: in ``tagged[A](x: A, f: A -> Tag[A]) = f(x)``,
    # ``tagged(r, if true => gid | else => gid)`` applies ``gid`` to a ``Tag``.
    returns: bool = False
    children: dict[int, _Place] = field(default_factory=dict)
    out: list[_Edge] = field(default_factory=list)
    into: list[_Edge] = field(default_factory=list)


@dataclass(eq=False, frozen=True, slots=True)
class _Edge:
    """The full chain of *source*, *add* outermost, flows into *target* without *strip*."""

    source: _Place
    target: _Place
    add: Chain
    strip: Chain
    exact: bool
    pin: bool
    # From a result into its context, which fills unknown places but carries no value.
    fill: bool
    constraint: Constraint
    # From a slot's result back to that of the function value given for it, see _counts.
    offer: _Offer | None

    @property
    def carries(self) -> bool:
        return self.exact or not self.fill

    def carry(self, chain: Chain) -> Chain:
        return strip_alias_wrappers(self.add + chain, self.strip)

    def asks(self, chain: Chain) -> Chain:
        """What *source* is asked for when *chain* is asked of *target*."""
        return strip_alias_wrappers(self.strip + chain, self.add)


def _common_suffix(chains: Sequence[Chain], join: Callable[[Sequence[Type]], Type | None]) -> Chain:
    """The longest common suffix of *chains*, whose arguments *join* joins."""
    if len(chains) == 1:
        # Unjoined, it keeps the variables whose own chains are read later.
        return chains[0]
    common: list[AliasRef] = []
    for depth in range(1, min(map(len, chains)) + 1):
        refs = [chain[-depth] for chain in chains]
        first = refs[0]
        if any(alias_declaration(ref) != alias_declaration(first) for ref in refs[1:]):
            break
        args: list[Type] = []
        for index in range(len(first.type_args)):
            joined = join([ref.type_args[index] for ref in refs])
            if joined is None:
                break
            args.append(joined)
        if len(args) != len(first.type_args):
            break
        same = all(a is b for a, b in zip(args, first.type_args))
        common.append(first if same else replace(first, type_args=tuple(args)))
    common.reverse()
    return tuple(common)


def _join_types(args: Sequence[Type]) -> Type | None:
    joined = args[0]
    for other in args[1:]:
        if expand_aliases(other) != expand_aliases(joined):
            return None
        joined = join_aliases(joined, other)
    return joined if all(convertible(arg, joined) for arg in args) else None


def _components(
    start: _Place, needs: Callable[[_Place], Iterator[_Place]]
) -> Iterator[list[_Place]]:
    """The strongly connected components *start* reaches, each after all those it needs.

    *needs* lists what a place depends on, leaving out what is solved by the time it is read.
    """
    index = {start: 0}
    low = {start: 0}
    stack = [start]
    walk = [(start, needs(start))]
    while walk:
        place, needed = walk[-1]
        for other in needed:
            if other in index:
                low[place] = min(low[place], index[other])
                continue
            index[other] = low[other] = len(index)
            stack.append(other)
            walk.append((other, needs(other)))
            break
        else:
            walk.pop()
            if walk:
                parent = walk[-1][0]
                low[parent] = min(low[parent], low[place])
            if low[place] == index[place]:
                component = []
                while True:
                    member = stack.pop()
                    component.append(member)
                    if member is place:
                        break
                component.reverse()
                yield component


def _same(left: Chain | None, right: Chain | None) -> bool:
    if left is None or right is None:
        return left is right
    return left is right or chains_identical(left, right)


def _entries(chain: Chain) -> tuple[object, ...]:
    """What tells the entries of *chain* apart: a declaration, or one of its applications."""
    # Equal arguments may carry different aliases, so an application is itself.
    return tuple(id(ref) if ref.type_args else alias_declaration(ref) for ref in chain)


class AliasFlow:
    """The places of one region and the flows between them."""

    def __init__(self, engine: Structure) -> None:
        self._engine = engine
        self._variables: dict[InferenceVarType, _Place] = {}
        self._places: list[_Place] = []
        self._edges: dict[tuple[_Place, _Place, object, object], _Edge] = {}
        # Parts still to link, see _follow.
        self._parts: deque[tuple[_Edge, _Place, _Place]] = deque()
        # Chains that must agree whatever the places take, compared once the region settles.
        self._checks: list[tuple[Chain, Chain, bool, Constraint]] = []
        # Unknown alias arguments met with others while valuing places.
        self._open: list[tuple[Type, Type, Constraint]] = []
        # Alias arguments already flowed along an edge into a variable that structure solved.
        self._told: set[tuple[_Place, _Place, int, int]] = set()
        # Values of the places of the graph as it stands, and those being computed.
        self._values: dict[_Place, Chain | None] = {}
        self._busy: set[_Place] = set()
        # Places whose value only wraps what is unknown: ``Id[A]`` while ``A`` is.
        self._wrapping: set[_Place] = set()
        # What parameter places are asked.
        self._asks: dict[_Place, Chain | None] = {}
        # Chain entries left out of a reading to end a cycle.
        self._dropped = 0
        self._read: dict[tuple[InferenceVarType | int, int], tuple[object, Type]] = {}

    # -- constraints ------------------------------------------------------

    def flow(
        self, value: Type, slot: Type, constraint: Constraint, *, pin: bool, fill: bool = False
    ) -> None:
        """Record that *value* goes into *slot*; with *pin*, the slot's variables state it.

        With *fill*, the slot is the context of a result: it fills the value's unknown
        places, and only exact positions reach it.
        """
        self._flow(value, slot, constraint, pin=pin, exact=False, fill=fill)

    def _flow(
        self,
        value: Type,
        slot: Type,
        constraint: Constraint,
        *,
        pin: bool,
        exact: bool,
        fill: bool,
        takes: bool = False,
        offer: _Offer | None = None,
    ) -> None:
        """:meth:`flow` down two types until one is a variable, whose place is then linked."""
        if isinstance(value, BottomType) or isinstance(slot, BottomType):
            return
        if fill and not exact:
            self._relate_arguments(value.aliases, slot.aliases, exact, constraint, fill=True)
        widened = None
        if isinstance(value, InferenceVarType) or isinstance(slot, InferenceVarType):
            enum = self._engine.structure(slot)
            if isinstance(enum, EnumType):
                member = self._engine.structure(value)
                if self._engine.widened_args(member, enum) is not None:
                    value = self._project(value, member, exact, constraint)
                    slot = self._project(slot, enum, exact, constraint)
                    widened = self._engine.widened_args(value, slot)
        else:
            widened = self._engine.widened_args(value, slot)
        if isinstance(slot, InferenceVarType):
            source = self._node(value, True, exact or exact_arguments(value), constraint)
            add = value.aliases if isinstance(value, InferenceVarType) else ()
            self._link(
                source,
                self._place(slot),
                add,
                slot.aliases,
                exact,
                pin,
                constraint,
                fill,
                offer,
            )
            return
        if isinstance(value, InferenceVarType):
            target = self._node(slot, False, exact or exact_arguments(slot), constraint)
            target.param = takes
            self._link(
                self._place(value),
                target,
                value.aliases,
                (),
                exact,
                pin,
                constraint,
                fill,
                offer,
            )
            return
        pairs = child_pairs(value, slot) if widened is None else widened
        if pairs is None:
            return
        if widened is None and (exact or not fill) and (value.aliases or slot.aliases):
            self._relate_arguments(value.aliases, slot.aliases, exact, constraint)
            self._checks.append((value.aliases, slot.aliases, exact, constraint))
        inner = exact or exact_arguments(slot)
        # Widened pairs are member arguments, not positions in the enum's parameters.
        params = [
            widened is None and not fill and self._engine.contravariant(slot, i)
            for i in range(len(pairs))
        ]
        for index, ((a, b), param) in enumerate(zip(pairs, params)):
            if param:
                # A function's parameter takes what the slot passes in.
                self._take(a)
                self._flow(
                    b, a, constraint, pin=pin, exact=inner, fill=False, takes=True, offer=offer
                )
                continue
            self._flow(a, b, constraint, pin=pin, exact=inner, fill=fill, offer=offer)
            if widened is not None and not fill and self._takes(value, index):
                self._take(a)
                self._flow(
                    b, a, constraint, pin=pin, exact=inner, fill=fill, takes=True, offer=offer
                )
            if any(params) and b.aliases and contains_inference_var(a):
                # As for a place that ``returns``: ``tagged(r, gid)``.
                taken = tuple(
                    self._place(variable)
                    for (part, _), param in zip(pairs, params)
                    if param
                    for variable in _variables_of(part)
                )
                self._flow(b, a, constraint, pin=False, exact=inner, fill=fill, offer=_of(taken))

    def _takes(self, member: Type, index: int) -> bool:
        """Whether the type argument *index* of a widened *member* is taken by it only.

        The enum it widens to may also give it: in ``Fe::Mk(gid)``, where another member of
        ``Fe[A, B]`` returns an ``A``, ``A`` is still passed to ``gid``.
        """
        return isinstance(member, RecordType) and self._engine.contravariant(member, index)

    def _project(self, typ: Type, structure: Type, exact: bool, constraint: Constraint) -> Type:
        """Expose a variable's argument places for substitution through an enum member."""
        if not isinstance(typ, InferenceVarType):
            return typ
        place = self._place(typ)
        parts = []
        for index, part in enumerate(type_children(structure)):
            child = self._child(place, index, exact, self._engine.contravariant(structure, index))
            variable = self._engine.fresh()
            self._variables[variable] = child
            self._engine.solve(variable, part, constraint)
            parts.append(variable)
        return replace_type_children(structure, tuple(parts))

    def _node(self, typ: Type, as_value: bool, exact: bool, constraint: Constraint) -> _Place:
        """The place of *typ*: a variable's own, else stated places for what it spells.

        With *as_value*, *typ* flows somewhere, so what its variables hold leaves it
        through its places and what its parameters are passed reaches them; else *typ*
        takes a value, and it is the other way around.
        """
        if isinstance(typ, InferenceVarType):
            return self._place(typ)
        place = self._new_place(exact)
        place.trait = exact_arguments(typ)
        place.stated, place.written, place.known = typ.aliases, not as_value, as_value and not exact
        inner = exact or exact_arguments(typ)
        for index, part in enumerate(type_children(typ)):
            param = self._engine.contravariant(typ, index)
            out_of_variable = as_value != param
            if isinstance(part, InferenceVarType):
                child = self._new_place(inner)
                variable = self._place(part)
                if param and as_value:
                    self._take(part)
                if out_of_variable:
                    self._link(variable, child, part.aliases, (), inner, False, constraint, False)
                else:
                    self._link(child, variable, (), part.aliases, inner, False, constraint, False)
            else:
                child = self._node(part, out_of_variable, inner, constraint)
            child.param = param
            place.children[index] = child
        if not as_value and any(child.param for child in place.children.values()):
            for child in place.children.values():
                child.returns = bool(child.stated) and not child.param and not child.exact
        return place

    # -- the graph --------------------------------------------------------

    def _new_place(self, exact: bool = False, param: bool = False) -> _Place:
        place = _Place(exact, param)
        self._places.append(place)
        return place

    def _place(self, variable: InferenceVarType) -> _Place:
        key = with_aliases(variable, ())
        place = self._variables.get(key)
        if place is None:
            place = self._variables[key] = self._new_place()
        return place

    def _take(self, typ: Type) -> None:
        """Mark the place of *typ*, if a variable, as what a function value takes.

        What is asked of it then decides it: with ``def fp(x: P) -> P``, the ``A`` of
        ``compose[A, B, C](f: A -> B, g: B -> C) -> A -> C`` is ``P`` in
        ``compose(res, fp)``.
        """
        if not isinstance(typ, InferenceVarType):
            return
        self._place(typ).param = True
        self._forget_values()

    def _child(self, place: _Place, index: int, exact: bool, param: bool) -> _Place:
        """The place of child *index* of *place*; *param* for a function's parameter."""
        exact = exact or place.exact or place.trait
        child = place.children.get(index)
        if child is not None:
            if exact and not child.exact:
                child.exact = True
                for edge in (*child.out, *child.into):
                    self._link(
                        edge.source,
                        edge.target,
                        (),
                        (),
                        True,
                        edge.pin,
                        edge.constraint,
                        edge.fill,
                        edge.offer,
                    )
            return child
        child = place.children[index] = self._new_place(exact, param)
        for edge in tuple(place.out):
            self._follow(edge, child, self._child(edge.target, index, exact, param))
        for edge in tuple(place.into):
            self._follow(edge, self._child(edge.source, index, exact, param), child)
        return child

    def _follow(self, edge: _Edge, source: _Place, target: _Place) -> None:
        """Link two parts of the places *edge* joins: a parameter the other way around.

        Queued, not recursive: linking parts reaches their parts, as deep as a type is.
        """
        self._parts.append((edge, source, target))
        if len(self._parts) > 1:
            return
        while self._parts:
            edge, source, target = self._parts[0]
            if source.param and not edge.fill:
                source, target = target, source
            self._link(
                source,
                target,
                (),
                (),
                edge.exact,
                edge.pin,
                edge.constraint,
                edge.fill,
                edge.offer,
            )
            if target.returns and source.stated is None and not (edge.fill or edge.exact):
                offer = _parameters(edge.source)
                self._link(target, source, (), (), False, False, edge.constraint, False, offer)
            self._parts.popleft()

    def _link(
        self,
        source: _Place,
        target: _Place,
        add: Chain,
        strip: Chain,
        exact: bool,
        pin: bool,
        constraint: Constraint,
        fill: bool,
        offer: _Offer | None = None,
    ) -> None:
        if source is target:
            return
        exact = exact or source.exact or target.exact
        key = source, target, _entries(add), _entries(strip)
        known = self._edges.get(key)
        if known is not None:
            exact, pin, fill = exact or known.exact, pin or known.pin, fill and known.fill
            offer = None if offer is None else known.offer
            if (exact, pin, fill, offer) == (known.exact, known.pin, known.fill, known.offer):
                return
            known.source.out.remove(known)
            known.target.into.remove(known)
        edge = _Edge(source, target, add, strip, exact, pin, fill, constraint, offer)
        self._edges[key] = edge
        source.out.append(edge)
        target.into.append(edge)
        self._forget_values()
        if source.trait != target.trait:
            self._make_trait(target if source.trait else source)
        if source.stated is not None:
            if pin or (exact and not source.known):
                self._state(target, edge.carry(source.stated), pin, constraint, source.written)
            elif target.stated is not None and edge.carries:
                self._relate_arguments(edge.carry(source.stated), target.stated, False, constraint)
        for index in {*source.children, *target.children}:
            child = source.children.get(index) or target.children[index]
            a = self._child(source, index, exact, child.param)
            b = self._child(target, index, exact, child.param)
            self._follow(edge, a, b)
        if exact:
            self._link(target, source, strip, add, True, pin, constraint, fill, offer)

    def _make_trait(self, start: _Place) -> None:
        """Mark *start* and the places flows join to it as of a type with exact arguments.

        In ``gid(gid(names))`` with ``names: array[Display[Name]]``, the ``Name`` stays exact
        through the element of both results.
        """
        pending = [start]
        while pending:
            place = pending.pop()
            if place.trait:
                continue
            place.trait = True
            pending += [edge.target for edge in place.out]
            pending += [edge.source for edge in place.into]

    def _state(
        self, place: _Place, chain: Chain, pin: bool, constraint: Constraint, written: bool
    ) -> None:
        """State the *chain* of *place*, and of the places equal to it or pinned by it."""
        written = written or pin
        if place.stated is not None:
            self._relate_arguments(chain, place.stated, True, constraint)
            self._checks.append((chain, place.stated, True, constraint))
            if not place.known and (place.written or not written):
                return
        else:
            place.stated = chain
        place.written, place.known = place.written or written, False
        self._forget_values()
        for edge in [edge for edge in place.out if edge.pin or edge.exact]:
            self._state(
                edge.target, edge.carry(place.stated), edge.pin, edge.constraint, place.written
            )

    def _relate_arguments(
        self,
        chain: Chain,
        stated: Chain,
        exact: bool,
        constraint: Constraint,
        *,
        fill: bool = False,
    ) -> None:
        """Relate the alias arguments of two chains that are to agree, while still open."""
        for x, y in matching_alias_refs(chain, stated):
            for a, b in zip(x.type_args, y.type_args, strict=True):
                if contains_inference_var(a) or contains_inference_var(b):
                    self._engine.solve(a, b, constraint, fill=fill)
                    self._flow(a, b, constraint, pin=False, exact=exact, fill=fill)

    # -- values -----------------------------------------------------------

    def _forget_values(self) -> None:
        self._values.clear()
        self._asks.clear()
        self._wrapping.clear()
        self._read.clear()

    def _asked(self, start: _Place) -> Chain | None:
        """What the functions the parameter *start* is passed to state.

        The closest common ancestor of what the parameter places it reaches state, through
        places holding its value only. It decides *start* rather than what is passed in, as
        ``let`` does: with ``def fp(x: P) -> P``, ``compose(res, fp)`` passes its parameter
        to ``fp`` through the result of the generic ``res``, so the parameter is ``P``.
        """
        if start in self._asks:
            return self._asks[start]
        fed = self._fed(frozenset((start,)))
        answers: dict[_Place, Chain | None] = {}

        def needs(place: _Place) -> Iterator[_Place]:
            for edge in place.out:
                target = edge.target
                if edge.fill or target.stated is not None or target in answers:
                    continue
                if target.param or not fed(target):
                    yield target

        for component in _components(start, needs):
            self._answer(component, fed, answers)
        self._asks[start] = answers[start]
        return answers[start]

    def _answer(
        self,
        component: list[_Place],
        fed: Callable[[_Place], bool],
        answers: dict[_Place, Chain | None],
    ) -> None:
        """Lower the *answers* of *component*, from nothing asked, until none changes."""
        members = set(component)
        for place in component:
            answers[place] = None
        # A dictionary for its order: each changed answer is read again once.
        pending: dict[_Place, None] = {place: None for place in component}
        while pending:
            place = next(iter(pending))
            del pending[place]
            found = []
            for edge in place.out:
                target = edge.target
                if edge.fill or not self._counts(edge):
                    continue
                if target.stated is not None:
                    below = target.stated if target.param else None
                else:
                    below = answers.get(target) if target.param or not fed(target) else None
                if below is not None:
                    found.append(edge.asks(below))
            old = answers[place]
            if old is not None:
                found.append(old)
            if not found:
                continue
            answer = _common_suffix(found, self._agreed)
            if not _same(old, answer):
                answers[place] = answer
                for edge in place.into:
                    if edge.source in members:
                        pending[edge.source] = None

    def _fed(self, blocked: frozenset[_Place]) -> Callable[[_Place], bool]:
        """The places a known value reaches without passing *blocked*, offers left out.

        What is asked of any other is asked of the value of a blocked parameter, over
        however many edges it arrives: in ``compose(res, fp)`` the result of ``res`` holds
        nothing else.
        """

        def fed(target: _Place) -> bool:
            reached = {target} | blocked
            pending = [] if target in blocked else [target]
            while pending:
                place = pending.pop()
                if place.stated is not None:
                    return True
                for edge in place.into:
                    source = edge.source
                    if edge.carries and edge.offer is None and source not in reached:
                        reached.add(source)
                        pending.append(source)
            return False

        return fed

    def _counts(self, edge: _Edge) -> bool:
        """Whether *edge* is an inflow: an offer is one while its target states nothing.

        A generic function given where ``Ref -> Name`` is expected converts through the
        common ancestor of what it is passed and ``Name``. Not one whose result known values
        reach past its parameters: ``gid(frr)`` returns a ``Ref``.
        """
        return edge.offer is None or not self._fed(frozenset(edge.offer()))(edge.target)

    def _joins_inflows(self, place: _Place) -> bool:
        return place.stated is None and not (place.param and self._asked(place) is not None)

    def _inflows(self, place: _Place) -> Iterator[_Edge]:
        """The edges whose sources decide the value of *place*."""
        if self._joins_inflows(place):
            yield from (edge for edge in place.into if edge.carries and self._counts(edge))

    def _value(self, place: _Place) -> Chain | None:
        """The chain of *place*, or ``None`` while nothing flows into it.

        One being valued, which an alias argument mentioning it reads, has that of the
        current round.
        """
        if place.stated is not None:
            return place.stated
        if place not in self._values:
            self._solve_components(place)
        return self._values[place]

    def _solve_components(self, start: _Place) -> None:
        """Value *start* and all it depends on, one strongly connected component at a time."""

        def needs(place: _Place) -> Iterator[_Place]:
            for edge in self._inflows(place):
                source = edge.source
                if not (source.stated is not None or source in self._values):
                    yield source

        for component in _components(start, needs):
            self._solve_component(component)

    def _solve_component(self, component: list[_Place]) -> None:
        """Raise the values of *component* together until none changes."""
        members = set(component)
        self._busy |= members
        for place in component:
            self._values[place] = None
        cyclic = len(component) > 1
        pending = component
        while pending:
            raised: dict[_Place, Chain | None] = {}
            for place in pending:
                if place.param:
                    asked = self._asked(place)
                    if asked is not None:
                        raised[place] = asked
                        continue
                found = []
                # Whether some inflow says more than what an unknown value is wrapped in.
                told = False
                # What an unknown value is wrapped in, where no inflow is known.
                wrapped = []
                for edge in self._inflows(place):
                    source = edge.source
                    value = self._value(source)
                    if value is not None:
                        found.append((edge.carry(value), edge.constraint))
                        told = told or source not in self._wrapping
                    elif edge.add and source not in members:
                        # A cycle states nothing: ``Fa(res)``, where ``A`` takes ``Id[A]``.
                        wrapped.append((edge.carry(()), edge.constraint))
                if told or not (found or wrapped):
                    self._wrapping.discard(place)
                else:
                    self._wrapping.add(place)
                found = found or wrapped
                old = self._values[place]
                if old is not None:
                    found.append((old, found[0][1]))
                raised[place] = self._join(found) if found else None
            changed = [p for p, value in raised.items() if not _same(self._values[p], value)]
            self._values.update(raised)
            # Only what a changed value flows into can change in the next round.
            targets = {
                edge.target: None
                for place in changed
                if cyclic
                for edge in place.out
                if edge.carries and edge.target in members
            }
            pending = list(targets)
        self._busy -= members

    def _join(self, found: Sequence[tuple[Chain, Constraint]]) -> Chain:
        """The closest common ancestor of the chains *found*."""
        first = found[0][0]
        if all(_same(first, chain) for chain, _ in found[1:]):
            return first
        constraint = found[0][1]
        return _common_suffix(
            [chain for chain, _ in found], lambda args: self._join_arguments(args, constraint)
        )

    def _join_arguments(self, args: Sequence[Type], constraint: Constraint) -> Type | None:
        """The join of the alias arguments *args*; unknown ones take it once settled."""
        unknown = [self._unknown(arg) for arg in args]
        known = [self.read(arg) for arg, open_ in zip(args, unknown) if not open_]
        joined = _join_types(known) if known else args[0]
        if joined is None:
            return None
        self._open.extend(
            (arg, joined, constraint)
            for arg, open_ in zip(args, unknown)
            if open_ and not self._equated(arg, joined)
        )
        return joined

    def _unknown(self, arg: Type) -> bool:
        """Whether *arg* is unsolved, or a variable solved in structure that no chain reaches."""
        if contains_inference_var(self._engine.structure(arg)):
            return True
        if not isinstance(arg, InferenceVarType) or self._place(arg) in self._busy:
            return False
        return self._filled(self._place(arg), set()) is None

    def _equated(self, arg: Type, joined: Type) -> bool:
        """Whether the unknown *arg* already takes what *joined* does."""
        if self._engine.structure(arg) != self._engine.structure(joined):
            return False
        if not (isinstance(arg, InferenceVarType) and isinstance(joined, InferenceVarType)):
            return contains_inference_var(self._engine.structure(arg))
        source, target = self._place(joined), self._place(arg)
        return source is target or any(edge.source is source for edge in target.into)

    # -- checks -----------------------------------------------------------

    def _compare(self, chain: Chain, stated: Chain, exact: bool, constraint: Constraint) -> None:
        """Reject a *chain* that cannot take, or with *exact* is not, the *stated* one."""
        agree = chains_identical if exact else chains_convertible
        if not agree(self._comparable(chain), self._comparable(stated)):
            self._engine.mismatch(constraint)

    def _comparable(self, chain: Chain) -> Chain:
        """*chain* read, with one spelling for each unsolved variable."""
        return tuple(
            replace(ref, type_args=tuple(map(self._engine.structure, ref.type_args)))
            for ref in self._read_chain(chain, frozenset())
        )

    def settle(self) -> None:
        """Solve unknown alias arguments and check the flows into what is now valued.

        Each round values the whole graph before adding any of the equations it left open,
        so the equations do not depend on the order of the constraints.
        """
        while True:
            self._forget_values()
            self._open = []
            for place in tuple(self._places):
                self._value(place)
            told = self._relate_stated()
            if not self._open and not told:
                break
            unknown = [self._unknown(joined) for _, joined, _ in self._open]
            for (argument, joined, constraint), both in zip(self._open, unknown):
                self._engine.solve(argument, joined, constraint)
                self._flow(joined, argument, constraint, pin=False, exact=False, fill=False)
                if both:
                    # Neither is known, so what either flows into fills both.
                    self._flow(argument, joined, constraint, pin=False, exact=False, fill=False)
        checks, self._checks = self._checks, []
        for place in tuple(self._places):
            value = self._value(place)
            if value is None:
                continue
            # A stated chain, and a parameter its functions decide, take what flows in;
            # another is the join of what flows in, without the aliases an edge strips.
            is_join = self._joins_inflows(place)
            for edge in place.into:
                if edge.exact or edge.fill or is_join and not edge.strip or not self._counts(edge):
                    continue
                # An unknown source is filled from the targets, this one among them.
                source = self._filled(edge.source, set()) or ()
                # As with the type argument written: ``Id[U]`` around what ``U`` takes.
                checks.append((edge.add + source, edge.strip + value, False, edge.constraint))
        for check in checks:
            if check[0] or check[1]:
                self._compare(*check)

    def _relate_stated(self) -> bool:
        """Relate the alias arguments of stated chains to those of what flows into them.

        In ``show-key(same(key(name)))`` the ``Key`` of ``show-key`` learns ``Name`` from the
        ``Key[Name]`` that ``same`` returns. Arguments with a variable unsolved in structure,
        on either side, are left open until they are equal; a solved one, as in
        ``describe(same(key(name)), ref)``, has the argument flow into it, once for each
        edge. Whether any did is returned.
        """
        told: list[tuple[Type, Type, Constraint]] = []
        for place in tuple(self._places):
            stated = place.stated
            if not stated or not any(ref.type_args for ref in stated):
                continue
            for edge in place.into:
                chain = None
                if edge.carries and self._counts(edge):
                    chain = self._value(edge.source)
                if chain is None:
                    continue
                refs = matching_alias_refs(edge.carry(chain), stated)
                for depth, (x, y) in enumerate(refs):
                    for index, (a, b) in enumerate(zip(x.type_args, y.type_args, strict=True)):
                        given, awaited = self._engine.structure(a), self._engine.structure(b)
                        if contains_inference_var(given) or contains_inference_var(awaited):
                            if given != awaited:
                                self._open.append((b, self.read(a), edge.constraint))
                            continue
                        key = edge.source, place, depth, index
                        if contains_inference_var(b) and key not in self._told:
                            self._told.add(key)
                            told.append((self.read(a), b, edge.constraint))
        for a, b, constraint in told:
            self._flow(a, b, constraint, pin=False, exact=False, fill=False)
        return bool(told)

    # -- reading ----------------------------------------------------------

    def read(self, typ: Type) -> Type:
        """*typ* with every variable replaced by its solution and alias chains."""
        return self._read_type(typ, frozenset())

    def expectation(
        self, typ: Type, fresh: Callable[[], Type], *, keep_params: bool, exact_only: bool
    ) -> Type:
        """:meth:`read`, hiding the chains the values of a region decide.

        With *exact_only*, only those beneath type arguments that are exact.
        """
        hidden = _Hidden(fresh, self._engine.takes if keep_params else None, not exact_only)
        return self._read_type(typ, frozenset(), hidden)

    def forget(self) -> None:
        """Drop what was read before structural unification moved on."""
        self._read.clear()

    def _read_type(
        self, typ: Type, reading: frozenset[_Place], hidden: _Hidden | None = None
    ) -> Type:
        if not contains_inference_var(typ):
            return typ
        if isinstance(typ, InferenceVarType):
            variable = with_aliases(typ, ()) if typ.aliases else typ
            read = self._read_place(variable, self._variables.get(variable), reading, hidden)
            if hidden is not None and hidden.hides:
                # A value only has to convert to what the occurrence strips.
                # An unsolved slot as hint would take what the value is built from.
                return hidden.fresh() if read == variable else read
            return prepend_aliases(read, self._slot_chain(typ, reading, hidden))
        children = type_children(typ)
        parts = tuple(
            self._read_type(part, reading, None if hidden is None else hidden.below(typ, index))
            for index, part in enumerate(children)
        )
        result: Type = typ
        if any(a is not b for a, b in zip(parts, children)):
            result = replace_type_children(typ, parts)
        chain = self._slot_chain(typ, reading, hidden)
        return result if chain == result.aliases else with_aliases(result, chain)

    def _slot_chain(self, typ: Type, reading: frozenset[_Place], hidden: _Hidden | None) -> Chain:
        """The chain *typ* is written with, as *hidden* lets it be seen."""
        if hidden is not None and hidden.returned:
            return ()
        return self._read_chain(typ.aliases, reading, hidden)

    def _read_place(
        self,
        structure: Type,
        place: _Place | None,
        reading: frozenset[_Place],
        hidden: _Hidden | None,
    ) -> Type:
        """*structure* with the chains of *place* and those below it."""
        # A variable is its own key: reading makes a new object of it each time.
        key = (
            structure if isinstance(structure, InferenceVarType) else id(structure),
            id(place),
        )
        dropped = self._dropped
        if hidden is None and (done := self._read.get(key)) is not None:
            return done[1]
        node, inside = structure, reading
        while isinstance(node, InferenceVarType):
            variable = with_aliases(node, ()) if node.aliases else node
            if place is None:
                place = self._variables.get(variable)
            solution = self._engine.solution_of(variable)
            if place is not None:
                inside = inside | {place}
            if solution is None:
                # The variable itself, not its representative: its position is its own.
                if place is None or hidden is not None:
                    return variable
                above = self._read_chain(self._filled(place, set()) or (), inside)
                return with_aliases(variable, above) if above else variable
            node = solution
        children = type_children(node)
        parts = [
            self._read_place(
                part,
                None if place is None else place.children.get(index),
                inside,
                None if hidden is None else hidden.below(node, index),
            )
            for index, part in enumerate(children)
        ]
        result: Type = node
        if any(a is not b for a, b in zip(parts, children)):
            result = replace_type_children(node, tuple(parts))
        chain: Chain = ()
        if place is not None and hidden is None:
            chain = self._filled(place, set()) or ()
        elif place is not None and place.written:
            chain = place.stated or ()
        if chain:
            chain = self._read_chain(chain, inside, hidden)
        if (
            hidden is not None
            and hidden.hides
            and not (place is not None and place.written)
            and (
                hidden.exact
                or not (
                    children or isinstance(result, (DecimalType, JsonType, EnumType, ExceptionType))
                )
            )
        ):
            return hidden.fresh()
        if chain != result.aliases:
            result = with_aliases(result, chain)
        # What no cycle cut short reads the same whatever is being read.
        # Nor does what is read while valuing, before every place read is final.
        if hidden is None and dropped == self._dropped and not self._busy:
            self._read[key] = (structure, place), result
        return result

    def _filled(self, place: _Place, seen: set[_Place]) -> Chain | None:
        """The chain of *place*; an unknown one is that of the places it flows to.

        ``None`` while those are unknown too. A value known to have no alias is not
        unknown: flowing into a ``P`` and a ``text`` gives no alias. A value that only wraps
        an unknown is filled too: in ``need(cmpo(gid, res))`` the ``Id[V]`` returned into a
        ``P`` leaves ``V`` to be ``P``, and the result to be an ``Id[P]`` of it.
        """
        value = self._value(place)
        # A place being valued is not filled: it would take the alias of its context.
        if place in self._busy or value is not None and place not in self._wrapping:
            return value
        seen.add(place)
        found = self._filled_through(place, seen, fill=False)
        context = self._filled_through(place, seen, fill=True)
        # A context stating a sibling of what takes the place is a mismatch, not a join.
        if found is None or (
            context is not None and _same(_common_suffix((found, context), self._agreed), context)
        ):
            found = context
        if value is None:
            return found
        # What the unknown inside a wrapping value takes comes after its wrappers.
        return value if found is None else value + strip_alias_wrappers(found, value)

    def _filled_through(self, place: _Place, seen: set[_Place], *, fill: bool) -> Chain | None:
        """What the places that *place* flows to ask of it: those of its context with *fill*."""
        found: Chain | None = None
        for edge in place.out:
            if edge.fill != fill or edge.target in seen or not self._counts(edge):
                continue
            below = self._filled(edge.target, seen)
            if below is not None:
                chain = edge.asks(below)
                found = chain if found is None else _common_suffix((found, chain), self._agreed)
        return found

    def _agreed(self, args: Sequence[Type]) -> Type | None:
        """The join of alias arguments as they stand, or ``None`` if they differ."""
        structures = [self._engine.structure(arg) for arg in args]
        return _join_types(structures)

    def _read_chain(
        self,
        chain: Chain,
        reading: frozenset[_Place],
        hidden: _Hidden | None = None,
    ) -> Chain:
        """*chain* with its arguments read, without entries mentioning a place in *reading*.

        Entries applied to such variables only, with others below, apply to what those
        make of each: in ``start(twice, use-name)`` the chain of ``T`` is ``Checked[V]``
        ``Checked[T]`` ``Name``, and its inner ``T`` is what follows, ``Name``.

        That ends the reading of every graph: in ``U -> Tag[U]`` the alias of ``U`` may
        mention ``U``. A variable merely equal to one being read is read like any other: in
        ``[res, res]`` the position of the elements' result is not the place of ``V``.
        """
        read: list[AliasRef] = []
        for index, ref in enumerate(chain):
            if not ref.type_args:
                read.append(ref)
                continue
            if reading and any(self._mentions(reading, argument) for argument in ref.type_args):
                self._dropped += 1
                rest = chain[index + 1 :]
                variables = [a for a in ref.type_args if isinstance(a, InferenceVarType)]
                if not rest or len(variables) != len(ref.type_args):
                    continue
                below = self._read_chain(rest, reading, hidden)
                args = tuple(
                    prepend_aliases(self._engine.structure(v), below)
                    if self._mentions(reading, v)
                    else self._read_type(v, reading, hidden)
                    for v in variables
                )
            else:
                args = tuple(self._read_type(arg, reading, hidden) for arg in ref.type_args)
            read.append(replace(ref, type_args=args))
        return tuple(read)

    def _mentions(self, places: frozenset[_Place], typ: Type) -> bool:
        """Whether *typ* is spelled with a variable whose place is one of *places*."""
        if isinstance(typ, InferenceVarType):
            return self._variables.get(with_aliases(typ, ())) in places
        return any(self._mentions(places, child) for child in type_children(typ))


def _variables_of(typ: Type) -> Iterator[InferenceVarType]:
    """The variables *typ* is spelled with."""
    if isinstance(typ, InferenceVarType):
        yield typ
    for child in type_children(typ):
        yield from _variables_of(child)


def _of(places: tuple[_Place, ...]) -> _Offer:
    return lambda: places


def _parameters(function: _Place) -> _Offer:
    """The parameters of *function*, which may be found only later."""
    return lambda: tuple(child for child in function.children.values() if child.param)


@dataclass(frozen=True, slots=True)
class _Hidden:
    fresh: Callable[[], Type]
    # Whether a child is read by a lambda for a parameter type, which then stays.
    reads: Callable[[Type, int], bool] | None
    hides: bool
    # What a function that is not a lambda returns: a stated chain there would dictate
    # the instance of a generic function, and with it the aliases of its parameters.
    returned: bool = False
    # Beneath an exact argument, where no type widens to another.
    exact: bool = False

    def below(self, node: Type, index: int) -> _Hidden | None:
        """The hiding for child *index* of *node*: one a lambda reads has none."""
        if self.reads is not None and self.reads(node, index):
            return None
        if self.reads is None and isinstance(node, FunctionType) and index == len(node.params):
            return replace(self, hides=True, returned=True)
        if not self.exact and exact_arguments(node):
            return replace(self, hides=True, exact=True)
        return self
