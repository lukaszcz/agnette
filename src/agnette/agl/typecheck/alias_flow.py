"""The alias chains of one inference region, settled by directed flow.

Structural unification ignores aliases. A *place* is a variable, or a position inside
what flows into one, and carries a state which only climbs from unknown, through
*collected* (the closest common ancestor of the values flowing in) to *stated* (written,
or fixed by a type argument of a trait). Values flow one way into their slots, except
under :func:`~agnette.agl.semantics.types.exact_arguments`, which makes both sides
equal. States only move up this order, so no order of constraints changes the result.
"""

from __future__ import annotations

from collections.abc import Callable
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
    Type,
    alias_declaration,
    chains_convertible,
    chains_identical,
    child_pairs,
    contains_inference_var,
    exact_arguments,
    join_aliases,
    matching_alias_refs,
    prepend_aliases,
    replace_type_children,
    same_identity,
    strip_alias_wrappers,
    type_children,
    with_aliases,
)

Chain = tuple[AliasRef, ...]


class Constraint(NamedTuple):
    """One value flowing into one slot, kept to report a chain that does not fit."""

    value: Type
    slot: Type
    token: object
    fill: bool


class Structure(Protocol):
    """What the alias layer asks of structural unification."""

    def fresh(self) -> InferenceVarType: ...

    def solution_of(self, variable: InferenceVarType) -> tuple[InferenceVarType, Type | None]: ...

    def structure(self, typ: Type) -> Type: ...

    def mentions(self, roots: frozenset[InferenceVarType], typ: Type) -> bool: ...

    def solve(self, left: Type, right: Type, constraint: Constraint) -> None: ...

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
    flipped: bool = False
    stated: bool = False
    # Stated by a written type or a type argument, which no sibling value decides.
    written: bool = False
    chain: Chain | None = None
    children: dict[int, _Place] = field(default_factory=dict)
    out: list[_Edge] = field(default_factory=list)
    into: list[_Edge] = field(default_factory=list)
    # The chains of values of known type that flowed in.
    known: list[tuple[Chain, Constraint]] = field(default_factory=list)


@dataclass(eq=False, frozen=True, slots=True)
class _Edge:
    """The full chain of *source*, *add* outermost, flows into *target* without *strip*."""

    source: _Place
    target: _Place
    add: Chain
    strip: Chain
    exact: bool
    pin: bool
    # From a result into its context, which fills unknown places but collects nothing.
    fill: bool
    constraint: Constraint


def _common_suffix(left: Chain, right: Chain, join: Callable[[Type, Type], Type | None]) -> Chain:
    """The longest common suffix of two chains whose arguments *join* joins."""
    common: list[AliasRef] = []
    for x, y in zip(reversed(left), reversed(right)):
        if alias_declaration(x) != alias_declaration(y):
            break
        args: list[Type] = []
        for a, b in zip(x.type_args, y.type_args, strict=True):
            joined = join(a, b)
            if joined is None:
                break
            args.append(joined)
        if len(args) != len(x.type_args):
            break
        same = all(a is b for a, b in zip(args, x.type_args))
        common.append(x if same else replace(x, type_args=tuple(args)))
    common.reverse()
    return tuple(common)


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
        self._pending: list[_Edge] = []
        # Variables standing for the joined arguments of an alias, and those left to solve.
        self._joins: set[InferenceVarType] = set()
        self._phantoms: list[tuple[Type, InferenceVarType, Constraint]] = []
        # Join variables of alias entries that some meeting chain does not share.
        self._abandoned: set[Type] = set()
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
        self._drain()

    def _flow(
        self,
        value: Type,
        slot: Type,
        constraint: Constraint,
        *,
        pin: bool,
        exact: bool,
        fill: bool = False,
    ) -> None:
        if isinstance(value, BottomType) or isinstance(slot, BottomType):
            return
        if isinstance(slot, InferenceVarType):
            self._flow_into_variable(value, slot, constraint, pin=pin, exact=exact, fill=fill)
            return
        if isinstance(value, InferenceVarType):
            target = self._fixed(slot, exact, constraint, fill=fill)
            source = self._place(value)
            self._link(source, target, value.aliases, (), exact, pin, constraint, fill=fill)
            return
        widened = self._engine.widened_args(value, slot)
        pairs = child_pairs(value, slot) if widened is None else widened
        if pairs is None:
            return
        if widened is None and (exact or not fill):
            self._check(value.aliases, slot.aliases, exact, constraint)
        inner = exact or exact_arguments(slot)
        for index, (a, b) in enumerate(pairs):
            if not fill and self._engine.contravariant(slot, index):
                # A function's parameter takes what the slot passes in.
                a, b = b, a
            self._flow(a, b, constraint, pin=pin, exact=inner, fill=fill)
        if (
            isinstance(value, FunctionType)
            and isinstance(slot, FunctionType)
            and contains_inference_var(value.result)
            and slot.result.aliases
        ):
            # A generic function's instance also takes an aliased result: both meet there.
            self._flow(slot.result, value.result, constraint, pin=False, exact=inner, fill=fill)

    def _flow_into_variable(
        self,
        value: Type,
        slot: InferenceVarType,
        constraint: Constraint,
        *,
        pin: bool,
        exact: bool,
        fill: bool,
    ) -> None:
        place = self._place(slot)
        if isinstance(value, InferenceVarType):
            source = self._place(value)
            self._link(
                source, place, value.aliases, slot.aliases, exact, pin, constraint, fill=fill
            )
            return
        structure = self._engine.structure(slot)
        widened = self._engine.widened_args(value, structure)
        if widened is None:
            self._into(value, place, slot.aliases, exact, pin, constraint, fill=fill)
            return
        # A widened member's arguments go to the arguments of the enum they instantiate.
        arguments = type_children(structure)
        for a, b in widened:
            part = self._engine.structure(b)
            if part not in arguments:
                # An argument the member declares itself.
                self._flow(a, b, constraint, pin=pin, exact=exact, fill=fill)
                continue
            child = self._child(place, arguments.index(part), exact, False)
            self._into(a, child, (), child.exact, pin, constraint, fill=fill)

    def _into(
        self,
        value: Type,
        place: _Place,
        strip: Chain,
        exact: bool,
        pin: bool,
        constraint: Constraint,
        *,
        fill: bool,
    ) -> None:
        """Let the type *value* flow into *place*."""
        if isinstance(value, InferenceVarType):
            source = self._place(value)
            self._link(source, place, value.aliases, strip, exact, pin, constraint, fill=fill)
            return
        inner = exact or exact_arguments(value)
        if fill and not (exact or place.exact):
            for index, part in enumerate(type_children(value)):
                child = self._child(place, index, inner, self._engine.contravariant(value, index))
                self._into(part, child, (), child.exact, pin, constraint, fill=fill)
            return
        chain = strip_alias_wrappers(value.aliases, strip)
        place.known.append((chain, constraint))
        self._contribute(place, chain, exact or place.exact or pin, constraint, written=pin)
        if place.stated:
            self._check(chain, place.chain or (), False, constraint)
        for index, part in enumerate(type_children(value)):
            child = self._child(place, index, inner, self._engine.contravariant(value, index))
            if child.flipped and not (child.exact or pin):
                self._out_of(child, part, child.exact, constraint, fill=fill)
                continue
            self._into(part, child, (), child.exact, pin, constraint, fill=fill)

    def _out_of(
        self, place: _Place, slot: Type, exact: bool, constraint: Constraint, *, fill: bool
    ) -> None:
        """Let what *place* holds flow into the type *slot*."""
        if isinstance(slot, InferenceVarType):
            target, strip = self._place(slot), slot.aliases
        else:
            target, strip = self._fixed(slot, exact, constraint, fill=fill), ()
        self._link(place, target, (), strip, exact, False, constraint, fill=fill)

    def _fixed(self, slot: Type, exact: bool, constraint: Constraint, *, fill: bool) -> _Place:
        """The places of a written type: stated, with its variables behind them."""
        place = self._new_place(exact)
        place.stated, place.written, place.chain = True, True, slot.aliases
        inner = exact or exact_arguments(slot)
        for index, part in enumerate(type_children(slot)):
            flipped = self._engine.contravariant(slot, index)
            if isinstance(part, InferenceVarType):
                child = self._new_place(inner, flipped)
                variable = self._place(part)
                if flipped and not inner:
                    self._link(
                        variable, child, part.aliases, (), inner, False, constraint, fill=fill
                    )
                else:
                    self._link(
                        child, variable, (), part.aliases, inner, False, constraint, fill=fill
                    )
            else:
                child = self._fixed(part, inner, constraint, fill=fill)
                child.flipped = flipped
            place.children[index] = child
        return place

    # -- the graph --------------------------------------------------------

    def _new_place(self, exact: bool = False, flipped: bool = False) -> _Place:
        place = _Place(exact, flipped)
        self._places.append(place)
        return place

    def _place(self, variable: InferenceVarType) -> _Place:
        key = with_aliases(variable, ())
        place = self._variables.get(key)
        if place is None:
            place = self._variables[key] = self._new_place()
        return place

    def _child(self, place: _Place, index: int, exact: bool, flipped: bool) -> _Place:
        """The place of child *index* of *place*; *flipped* for a function's parameter."""
        exact = exact or place.exact
        child = place.children.get(index)
        if child is not None:
            if exact and not child.exact:
                child.exact = True
                for edge in (*child.out, *child.into):
                    self._follow(replace(edge, exact=True), edge.source, edge.target)
            return child
        child = place.children[index] = self._new_place(exact, flipped)
        for edge in tuple(place.out):
            self._follow(edge, child, self._child(edge.target, index, exact, flipped))
        for edge in tuple(place.into):
            self._follow(edge, self._child(edge.source, index, exact, flipped), child)
        return child

    def _follow(self, edge: _Edge, source: _Place, target: _Place) -> None:
        """Link two parts of the places *edge* joins, as *edge* joins those.

        Parameters of functions flow the other way, unless a context fills them.
        """
        if source.flipped and not edge.fill:
            source, target = target, source
        self._link(source, target, (), (), edge.exact, edge.pin, edge.constraint, fill=edge.fill)

    def _link(
        self,
        source: _Place,
        target: _Place,
        add: Chain,
        strip: Chain,
        exact: bool,
        pin: bool,
        constraint: Constraint,
        *,
        fill: bool,
    ) -> None:
        if source is target:
            return
        exact = exact or source.exact or target.exact
        key = source, target, _entries(add), _entries(strip)
        known = self._edges.get(key)
        if known is not None:
            if (known.exact or not exact) and (known.pin or not pin) and (fill or not known.fill):
                return
            exact, pin, fill = exact or known.exact, pin or known.pin, fill and known.fill
            known.source.out.remove(known)
            known.target.into.remove(known)
        edge = _Edge(source, target, add, strip, exact, pin, fill, constraint)
        self._edges[key] = edge
        self._read.clear()
        source.out.append(edge)
        target.into.append(edge)
        for index in {*source.children, *target.children}:
            child = source.children.get(index) or target.children[index]
            a = self._child(source, index, exact, child.flipped)
            b = self._child(target, index, exact, child.flipped)
            self._follow(edge, a, b)
        if exact:
            self._link(target, source, strip, add, True, pin, constraint, fill=fill)
        self._pending.append(edge)

    def _drain(self) -> None:
        while self._pending:
            self._push(self._pending.pop())

    def _push(self, edge: _Edge) -> None:
        source = edge.source
        if source.chain is None or (edge.fill and not edge.exact):
            return
        chain = strip_alias_wrappers(edge.add + source.chain, edge.strip)
        stated = edge.pin or (edge.exact and source.stated)
        written = edge.pin or (edge.exact and source.written)
        self._contribute(edge.target, chain, stated, edge.constraint, written=written)
        self._check_edge(edge, settled=True)

    def _check_edge(self, edge: _Edge, *, settled: bool) -> None:
        """Check a one-way flow into a stated place, if its source can no longer change."""
        source, target = edge.source, edge.target
        if edge.exact or edge.fill or not target.stated or source.chain is None:
            return
        if settled and (source.exact or any(e.exact for e in source.into)):
            return
        chain = strip_alias_wrappers(edge.add + source.chain, edge.strip)
        self._check(chain, target.chain or (), False, edge.constraint)

    def _contribute(
        self,
        place: _Place,
        chain: Chain,
        stated: bool,
        constraint: Constraint,
        *,
        written: bool,
    ) -> None:
        if written and not place.written:
            place.written = True
            self._pending.extend(place.out)
        old = place.chain
        if place.stated:
            if stated:
                self._check(chain, old or (), True, constraint)
            return
        if stated:
            place.stated, place.chain = True, chain
            for inflow, origin in place.known:
                self._check(inflow, chain, False, origin)
            for edge in place.into:
                self._check_edge(edge, settled=True)
        elif old is None:
            place.chain = chain
        else:
            joined = self._join(old, chain, constraint)
            if len(joined) == len(old) and all(a is b for a, b in zip(joined, old)):
                return
            place.chain = joined
        self._read.clear()
        self._pending.extend(place.out)

    # -- chains -----------------------------------------------------------

    def _check(self, chain: Chain, stated: Chain, exact: bool, constraint: Constraint) -> None:
        """Reject a *chain* that cannot take, or with *exact* is not, the *stated* one."""
        if not chain and not stated:
            return
        for x, y in matching_alias_refs(chain, stated):
            for a, b in zip(x.type_args, y.type_args, strict=True):
                if contains_inference_var(a) or contains_inference_var(b):
                    self._engine.solve(a, b, constraint)
                    self._flow(a, b, constraint, pin=False, exact=exact)
        self._drain()
        agree = chains_identical if exact else chains_convertible
        if not agree(self._comparable(chain), self._comparable(stated)):
            self._engine.mismatch(constraint)

    def _comparable(self, chain: Chain) -> Chain:
        """*chain* read, with one spelling for each unsolved variable."""
        return tuple(
            replace(ref, type_args=tuple(map(self._engine.structure, ref.type_args)))
            for ref in self._read_chain(chain, frozenset())
        )

    def _join(self, left: Chain, right: Chain, constraint: Constraint) -> Chain:
        """The longest common suffix of two chains, their arguments joined."""

        def join(a: Type, b: Type) -> Type | None:
            known = self._engine.structure(a), self._engine.structure(b)
            if known[0] != known[1] and not any(map(contains_inference_var, known)):
                return None
            return self._join_argument(a, b, constraint)

        common = _common_suffix(left, right, join)
        # An unknown argument takes nothing from an entry the chains turn out not to share.
        kept = len(common)
        for ref in (*left[: len(left) - kept], *right[: len(right) - kept]):
            self._abandoned.update(
                arg
                for arg in ref.type_args
                if isinstance(arg, InferenceVarType) and arg in self._joins
            )
        return common

    def _agreed(self, left: Type, right: Type) -> Type | None:
        """The join of two alias arguments as they stand, or ``None`` if they differ."""
        known = self._engine.structure(left), self._engine.structure(right)
        return join_aliases(*known) if known[0] == known[1] else None

    def _join_argument(self, left: Type, right: Type, constraint: Constraint) -> Type:
        if left is right or (
            not contains_inference_var(left)
            and not contains_inference_var(right)
            and same_identity(left, right)
        ):
            return left
        incoming: tuple[Type, ...]
        if isinstance(left, InferenceVarType) and left in self._joins:
            variable, incoming = left, (right,)
        else:
            variable, incoming = self._engine.fresh(), (left, right)
            self._joins.add(variable)
        for argument in incoming:
            if contains_inference_var(self._engine.structure(argument)):
                self._phantoms.append((argument, variable, constraint))
            else:
                self._engine.solve(argument, variable, constraint)
            self._flow(argument, variable, constraint, pin=False, exact=False)
        return variable

    def settle(self) -> None:
        """Solve joined unknown alias arguments and check the flows left open."""
        self._read.clear()
        phantoms, self._phantoms = self._phantoms, []
        for argument, variable, constraint in phantoms:
            if variable not in self._abandoned:
                self._engine.solve(argument, variable, constraint)
        self._read.clear()
        for place in self._places:
            if place.stated:
                for edge in place.into:
                    self._check_edge(edge, settled=False)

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
        self, typ: Type, owners: frozenset[InferenceVarType], hidden: _Hidden | None = None
    ) -> Type:
        if not contains_inference_var(typ):
            return typ
        if isinstance(typ, InferenceVarType):
            variable = with_aliases(typ, ()) if typ.aliases else typ
            read = self._read_place(variable, self._variables.get(variable), owners, hidden)
            if hidden is not None and hidden.hides:
                # A value only has to convert to what the occurrence strips.
                # An unsolved slot as hint would take what the value is built from.
                return hidden.fresh() if read == variable else read
            return prepend_aliases(read, self._slot_chain(typ, owners, hidden))
        children = type_children(typ)
        parts = tuple(
            self._read_type(part, owners, None if hidden is None else hidden.below(typ, index))
            for index, part in enumerate(children)
        )
        result: Type = typ
        if any(a is not b for a, b in zip(parts, children)):
            result = replace_type_children(typ, parts)
        chain = self._slot_chain(typ, owners, hidden)
        return result if chain == result.aliases else with_aliases(result, chain)

    def _slot_chain(
        self, typ: Type, owners: frozenset[InferenceVarType], hidden: _Hidden | None
    ) -> Chain:
        """The chain *typ* is written with, as *hidden* lets it be seen."""
        if hidden is not None and hidden.returned:
            return ()
        return self._read_chain(typ.aliases, owners, hidden)

    def _read_place(
        self,
        structure: Type,
        place: _Place | None,
        owners: frozenset[InferenceVarType],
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
        node, inside = structure, owners
        while isinstance(node, InferenceVarType):
            variable = with_aliases(node, ()) if node.aliases else node
            if place is None or (place.chain is None and not place.children and not place.out):
                place = self._variables.get(variable, place)
            root, solution = self._engine.solution_of(variable)
            if solution is None:
                # The variable itself, not its representative: its position is its own.
                return variable
            node, inside = solution, inside | {root}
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
        chain = () if place is None else self._filled(place, set())
        if chain:
            chain = self._read_chain(chain, inside, hidden)
        if (
            hidden is not None
            and hidden.hides
            and place is not None
            and place.chain is not None
            and not place.written
        ):
            if children or isinstance(result, (DecimalType, JsonType, EnumType, ExceptionType)):
                chain = ()
            else:
                return hidden.fresh()
        if chain != result.aliases:
            result = with_aliases(result, chain)
        # What no cycle cut short reads the same under any owners.
        if hidden is None and dropped == self._dropped:
            self._read[key] = (structure, place), result
        return result

    def _filled(self, place: _Place, seen: set[_Place]) -> Chain:
        """The chain of *place*; an unknown one is that of the places it flows to."""
        if place.chain is not None:
            return place.chain
        seen.add(place)
        found: Chain | None = None
        for edge in place.out:
            if edge.target in seen:
                continue
            below = self._filled(edge.target, seen)
            chain = strip_alias_wrappers(edge.strip + below, edge.add)
            if below:
                found = chain if found is None else _common_suffix(found, chain, self._agreed)
        return found or ()

    def _read_chain(
        self,
        chain: Chain,
        owners: frozenset[InferenceVarType],
        hidden: _Hidden | None = None,
    ) -> Chain:
        """*chain* with its arguments read, without entries mentioning an owner."""
        read: list[AliasRef] = []
        for ref in chain:
            if not ref.type_args:
                read.append(ref)
                continue
            if owners and any(self._engine.mentions(owners, arg) for arg in ref.type_args):
                self._dropped += 1
                continue
            args = tuple(self._read_type(argument, owners, hidden) for argument in ref.type_args)
            read.append(replace(ref, type_args=args))
        return tuple(read)


@dataclass(frozen=True, slots=True)
class _Hidden:
    fresh: Callable[[], Type]
    # Whether a child is read by a lambda for a parameter type, which then stays.
    reads: Callable[[Type, int], bool] | None
    hides: bool
    # What a function that is not a lambda returns: a stated chain there would dictate
    # the instance of a generic function, and with it the aliases of its parameters.
    returned: bool = False

    def below(self, node: Type, index: int) -> _Hidden | None:
        """The hiding for child *index* of *node*: one a lambda reads has none."""
        if self.reads is not None and self.reads(node, index):
            return None
        if self.reads is None and isinstance(node, FunctionType) and index == len(node.params):
            return replace(self, hides=True, returned=True)
        if not self.hides and exact_arguments(node):
            return replace(self, hides=True)
        return self
