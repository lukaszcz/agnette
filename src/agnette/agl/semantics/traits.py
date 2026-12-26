"""Trait constraints, givens and goal resolution.

A declaration's constraint block is a tuple of :class:`ConstraintSpec`. Inside
the declaration each entry is a *given*, together with the supertraits it
entails (:func:`givens_of`). A *goal* is a :class:`TraitType` an operation
needs, and :func:`solve_goal` resolves it in the order below:

1. an argument that still contains an unsolved inference variable makes the
   goal an ambiguity (:attr:`GoalFailure.UNKNOWN`). The checker therefore
   solves a goal free of inference variables at its site and only the rest at
   the close of their inference region;
2. a builtin trait that accepts no instances is derived from the argument's structure by
   :func:`~agnette.agl.semantics.type_table.satisfies`, reading only the positions that
   matter to the trait. The givens solve type-variable leaves and can discharge a
   dictionary key's ``Hashable`` goal directly.
   ``Decodable`` adds three predicates (:func:`_derives`) around it: a whole
   ``unit`` is accepted, every free type variable must be ``Decodable``, and the schema must
   be finite. The checker explains a failed builtin goal through
   :func:`builtin_goal_obstacle`. A trait that accepts instances is derived last instead
   (``Show`` and ``Complete``, which every type has);
3. for a trait that accepts no instances, the givens, ignoring aliases;
4. else the givens and the instances, competing. A given provides the goal, and an
   instance's head matches it (:func:`~agnette.agl.semantics.instances.match_head`), with
   none, some or all of its aliases expanded; the candidate needing the least expansion
   solves it, and candidates none of which needs the least are an ambiguity. A given wins
   against an instance needing as much, so a declaration's own constraint beats an
   instance. A builtin trait takes the first such given in entry order (``Show`` evidence
   may differ between them); two distinct paths to a user trait (a supertrait diamond)
   are an ambiguity. An instance solves the goal if its context goals, solved the same
   way with the types the head bound, are. A builtin trait that accepts instances is
   derived only when no candidate matches, and its derivation may be composed of further goals
   (``Complete`` of an optional, of the one for its value type).

:func:`goal_may_hold` is the same resolution for a caller that may defer on
unknown arguments. A builtin trait is the declaration the table indexes for it
(:meth:`~agnette.agl.semantics.type_table.TypeTable.builtin_trait`), so a goal
a host operation phrases (``TypeTable.builtin_trait``) matches a given spelled
through the standard library's declaration.
"""

from __future__ import annotations

import enum
from collections.abc import Callable, Collection, Container, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import cast

from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.modules.ids import ModuleId
from agnette.agl.semantics.completion import optional_value_type
from agnette.agl.semantics.instances import head_covers_receiver, head_matches, match_heads
from agnette.agl.semantics.type_table import (
    BuiltinGiven,
    ConstraintSpec,
    DataProperty,
    DeclId,
    InstanceDef,
    MutableField,
    NonDataField,
    NonDataLeaf,
    SuperStep,
    TraitDef,
    TraitMember,
    TypeTable,
    qualified_decl_name,
    satisfies,
)
from agnette.agl.semantics.types import (
    EnumType,
    InternedTypeId,
    RecordType,
    TraitType,
    Type,
    TypePool,
    TypeVarType,
    UnitType,
    contains_inference_var,
    expands_to,
    free_type_vars,
    match_type_template,
    spell_bounded,
    substitute,
    types_can_unify,
)
from agnette.agl.semantics.wire import WireObstacle, reached_through
from agnette.util.graph import is_cycle, reachable_from, sccs

__all__ = [
    "NO_GIVENS",
    "Applicability",
    "ConstraintSpec",
    "GoalFailure",
    "Given",
    "Givens",
    "InheritedMemberIndex",
    "InheritedMembers",
    "InstanceUse",
    "Solved",
    "SuperStep",
    "Unsolved",
    "builtin_goal_obstacle",
    "entailed_entries",
    "fixing_type_vars",
    "find_trait_member",
    "given_oracle",
    "givens_of",
    "implied_for",
    "goal_may_hold",
    "owning_enum_widenings",
    "solve_goal",
    "supertrait_cycle",
    "trait_applicability",
]


@dataclass(frozen=True, slots=True)
class Given:
    """A trait application available inside a declaration.

    ``entry`` indexes the constraint entry it comes from, and ``path`` is the
    projection from that entry's trait through ``TraitDef.supertraits`` (empty
    for the entry itself).
    """

    trait: TraitType
    entry: int
    path: tuple[SuperStep, ...] = ()


@dataclass(frozen=True, slots=True)
class Givens:
    """A declaration's constraint entries, before supertrait projection."""

    entries: tuple[Given, ...]


NO_GIVENS = Givens(())


def _supertraits(
    trait: TraitType, table: TypeTable, relevant: Container[DeclId] | None = None
) -> tuple[TraitType, ...]:
    """Return the direct supertraits of *trait*, instantiated at its arguments."""
    definition = table.traits_by_id()[trait.decl_id]
    if not definition.supertraits:
        return ()
    subst: Mapping[str, Type] = dict(zip(definition.type_params, trait.type_args, strict=True))
    return tuple(
        substitute(super_trait, subst)
        for super_trait in definition.supertraits
        if relevant is None or super_trait.decl_id in relevant
    )


#: The types each parameter may stand for, keyed so that those differing in aliases are kept
#: apart where aliases decide which paths provide a goal.
type _Requirements = dict[str, dict[Type | InternedTypeId, Type]]


def _union_requirements(alternatives: Iterator[_Requirements]) -> _Requirements | None:
    """Merge fresh alternatives; a parameter unrestricted in any branch stays so."""
    combined = next(alternatives, None)
    if combined is None:
        return None
    for required in alternatives:
        for name in combined.keys() - required.keys():
            del combined[name]
        for name, values in combined.items():
            values.update(required[name])
    return combined


def _pull_back_arguments(
    params: tuple[str, ...],
    patterns: tuple[Type, ...],
    allowed: _Requirements,
    target_params: tuple[str, ...],
    key: Callable[[Type], Type | InternedTypeId],
    *,
    unknowns: bool,
) -> _Requirements | None:
    """Project an edge's requirements onto each parameter; absent parameters are unrestricted."""
    required: _Requirements = {}
    for name, pattern in zip(target_params, patterns, strict=True):
        if (values := allowed.get(name)) is None:
            continue
        choices = _union_requirements(
            {param: {key(typ): typ} for param, typ in match.bindings}
            for value in values.values()
            if (
                match := match_type_template(
                    pattern, value, params, require_all_bound=False, allow_unknown_actual=unknowns
                )
            )
            is not None
        )
        if choices is None:
            return None
        for param, options in choices.items():
            if unknowns:
                # Two different partial types can unify; either alone is a necessary condition.
                required.setdefault(param, options)
            else:
                # Structurally: each side is necessary, whatever aliases the other names.
                structures = set(options.values())
                intersection = {
                    k: typ for k, typ in required.get(param, options).items() if typ in structures
                }
                if not intersection:
                    return None
                required[param] = intersection
    return required


def _supertrait_requirements[R](
    target: DeclId,
    at_target: R,
    definitions: Mapping[DeclId, TraitDef],
    relevant: Container[DeclId] | None,
    combine: Callable[[TraitDef, list[tuple[TraitType, R]]], R | None],
) -> Callable[[DeclId], R | None]:
    """Memoize requirements bottom-up, visiting only ancestors of each queried declaration."""
    memo: dict[DeclId, R | None] = {target: at_target}

    def requirements(decl_id: DeclId) -> R | None:
        pending = [decl_id]
        while pending:
            current = pending.pop()
            if current in memo:
                continue
            definition = definitions[current]
            edges = [
                edge
                for edge in definition.supertraits
                if relevant is None or edge.decl_id in relevant
            ]
            missing = [edge.decl_id for edge in edges if edge.decl_id not in memo]
            if missing:
                pending.append(current)
                pending.extend(missing)
                continue
            memo[current] = combine(
                definition,
                [(edge, value) for edge in edges if (value := memo[edge.decl_id]) is not None],
            )
        return memo[decl_id]

    return requirements


def _itself(typ: Type) -> Type:
    return typ


def _argument_filter(
    target: DeclId,
    target_prefix: tuple[Type, ...],
    definitions: Mapping[DeclId, TraitDef],
    relevant: set[DeclId] | None = None,
    *,
    unknowns: bool = False,
    aliases: bool = False,
) -> Callable[[DeclId, Iterable[tuple[str, Type]]], bool]:
    """Prune paths with per-argument requirements; check correlations at the target.

    With *aliases*, an argument must also be a required type with some aliases expanded.
    """
    pool = TypePool()
    key: Callable[[Type], Type | InternedTypeId] = pool.exact_key if aliases else _itself

    def combine(
        definition: TraitDef, edges: list[tuple[TraitType, _Requirements]]
    ) -> _Requirements | None:
        return _union_requirements(
            required
            for edge, allowed in edges
            if (
                required := _pull_back_arguments(
                    definition.type_params,
                    edge.type_args,
                    allowed,
                    definitions[edge.decl_id].type_params,
                    key,
                    unknowns=unknowns,
                )
            )
            is not None
        )

    at_target = {
        name: {key(arg): arg}
        for name, arg in zip(definitions[target].type_params, target_prefix, strict=False)
    }
    requirements = _supertrait_requirements(target, at_target, definitions, relevant, combine)

    def can_reach(decl_id: DeclId, arguments: Iterable[tuple[str, Type]]) -> bool:
        required = requirements(decl_id)
        return required is not None and all(
            name not in required or allows(required[name].values(), arg) for name, arg in arguments
        )

    def allows(values: Collection[Type], arg: Type) -> bool:
        if aliases:
            return any(expands_to(value, arg) for value in values)
        return arg in values or (unknowns and any(types_can_unify(arg, v) for v in values))

    return can_reach


def _argument_dependencies(
    target: DeclId,
    indices: tuple[int, ...],
    definitions: Mapping[DeclId, TraitDef],
    relevant: Container[DeclId] | None = None,
) -> Callable[[DeclId], tuple[int, ...] | None]:
    """Find argument positions that affect the target; ``None`` means unreachable."""

    def combine(
        definition: TraitDef, edges: list[tuple[TraitType, tuple[int, ...]]]
    ) -> tuple[int, ...] | None:
        if not edges:
            return None
        used = {
            name
            for edge, args in edges
            for i in args
            for name in free_type_vars(edge.type_args[i], alias_args=True)
        }
        return tuple(i for i, name in enumerate(definition.type_params) if name in used)

    return _supertrait_requirements(target, indices, definitions, relevant, combine)


def _subtraits_index(
    roots: Iterable[DeclId], definitions: Mapping[DeclId, TraitDef]
) -> dict[DeclId, set[DeclId]]:
    """Index reverse inheritance edges within the roots' supertrait closure."""
    subtraits: dict[DeclId, set[DeclId]] = {}
    pending = list(roots)
    visited: set[DeclId] = set()
    while pending:
        decl_id = pending.pop()
        if decl_id in visited:
            continue
        visited.add(decl_id)
        subtraits.setdefault(decl_id, set())
        for edge in definitions[decl_id].supertraits:
            subtraits.setdefault(edge.decl_id, set()).add(decl_id)
            pending.append(edge.decl_id)
    return subtraits


def _reachable_subtraits(
    targets: Iterable[DeclId], subtraits: Mapping[DeclId, set[DeclId]]
) -> set[DeclId]:
    return set(reachable_from(targets, lambda decl_id: subtraits.get(decl_id, ())))


def on_the_variable(application: TraitType, table: TypeTable) -> TraitType:
    """Constrain the variable itself where a ``Decodable`` entry names it through an alias.

    Its evidence then describes the type under the name the caller uses for it.
    """
    if table.builtin_trait_kind(application) is BuiltinTrait.DECODABLE:
        argument = application.type_args[0]
        if isinstance(argument, TypeVarType):
            return replace(application, type_args=(TypeVarType(argument.name),))
    return application


def _ignores_aliases(goal: TraitType, table: TypeTable) -> bool:
    """Whether *goal*'s trait is derived from structure alone: one accepting no instances."""
    kind = table.builtin_trait_kind(goal)
    return kind is not None and not kind.accepts_instances


def _expands(source: tuple[Type, ...], expansion: tuple[Type, ...]) -> bool:
    """Whether the trait arguments *expansion* are *source* with some aliases expanded."""
    return all(map(expands_to, source, expansion))


def _closure(
    given: Given,
    definitions: Mapping[DeclId, TraitDef],
    targets: set[DeclId] | TraitType,
    relevant: set[DeclId],
    accepts: Callable[[TraitType], bool] | None = None,
    *,
    ignore_aliases: bool = False,
) -> tuple[Given, ...]:
    """Return up to two paths per application, targeting declarations or a goal.

    A goal is targeted by the applications structurally equal to it that *accepts* takes,
    by default those equal to it, or all of them with *ignore_aliases*. An accepted
    application is the goal with none, some or all of its aliases expanded, unless they are
    ignored, so paths reaching any other are pruned. Elsewhere applications differing in
    aliases alone count as one.
    """
    if given.trait.decl_id not in relevant:
        return ()
    exact = targets if isinstance(targets, TraitType) else None
    target_ids = {targets.decl_id} if isinstance(targets, TraitType) else targets
    if accepts is None and exact is not None and not ignore_aliases:
        accepts = exact.__eq__
    # Telling alias variants apart without pruning them would walk exponentially many.
    aliases = exact is not None and not ignore_aliases
    pool = TypePool()
    found: list[Given] = []
    counts: dict[tuple[DeclId, tuple[Type | InternedTypeId, ...]], int] = {}
    can_reach = (
        _argument_filter(exact.decl_id, exact.type_args, definitions, relevant, aliases=aliases)
        if exact is not None
        else None
    )
    needed = (
        _argument_dependencies(
            exact.decl_id, tuple(range(len(exact.type_args))), definitions, relevant
        )
        if exact is not None
        else None
    )

    def edges(
        application: TraitType, projection: tuple[SuperStep, ...]
    ) -> Iterator[tuple[TraitType, tuple[SuperStep, ...]]]:
        definition = definitions[application.decl_id]
        subst = dict(zip(definition.type_params, application.type_args, strict=True))
        for index, super_trait in enumerate(definition.supertraits):
            if super_trait.decl_id in relevant:
                yield (
                    substitute(super_trait, subst),
                    (*projection, SuperStep(application.decl_id, index)),
                )

    pending = [iter(((given.trait, given.path),))]
    while pending:
        item = next(pending[-1], None)
        if item is None:
            pending.pop()
            continue
        application, projection = item
        if can_reach is not None and not can_reach(
            application.decl_id,
            zip(definitions[application.decl_id].type_params, application.type_args, strict=True),
        ):
            continue
        # Discarded arguments cannot change which paths provide the exact goal.
        indices = needed(application.decl_id) if needed is not None else None
        args = application.type_args
        if indices is not None:
            args = tuple(args[i] for i in indices)
        key = application.decl_id, tuple(map(pool.exact_key, args)) if aliases else args
        count = counts.get(key, 0)
        if count == 2:
            continue
        counts[key] = count + 1
        if application.decl_id in target_ids and (accepts is None or accepts(application)):
            found.append(Given(application, given.entry, projection))
        pending.append(edges(application, projection))
    return tuple(found)


def givens_of(constraints: Sequence[ConstraintSpec], table: TypeTable) -> Givens:
    """Return the constraint entries; supertraits are resolved when needed."""
    return Givens(
        tuple(Given(constraint.trait, index) for index, constraint in enumerate(constraints))
    )


def entailed_entries(
    constraints: Sequence[ConstraintSpec], table: TypeTable
) -> tuple[tuple[int, int], ...]:
    """Return ``(entailed, entailing)`` supertrait pairs in entailing entry order."""
    entries: dict[DeclId, list[int]] = {}
    for index, constraint in enumerate(constraints):
        entries.setdefault(constraint.trait.decl_id, []).append(index)
    if len(constraints) < 2:
        return ()

    definitions = table.traits_by_id()
    subtraits = _subtraits_index(entries, definitions)
    pairs: list[tuple[int, int]] = []
    for decl_id, targets in entries.items():
        relevant = _reachable_subtraits((decl_id,), subtraits)
        sources = relevant - {decl_id}
        for index in targets:
            goal = constraints[index].trait
            ignoring = _ignores_aliases(goal, table)
            # Entries on one derived trait may differ in aliases alone.
            for source in (*sources, decl_id) if ignoring else sources:
                for entry in entries.get(source, ()):
                    given = Given(constraints[entry].trait, entry)
                    if entry != index:
                        for _ in _closure(
                            given, definitions, goal, relevant, ignore_aliases=ignoring
                        ):
                            pairs.append((entry, index))
    return tuple((index, entry) for entry, index in sorted(pairs))


class GoalFailure(enum.Enum):
    """Why a goal has no solution."""

    UNKNOWN = "unknown"
    UNSATISFIED = "unsatisfied"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True, slots=True)
class InstanceUse:
    """An instance applied to a goal: its context goals, each with how it was solved.

    ``type_args`` pairs each type parameter of the instance with what the goal makes it.
    """

    instance: InstanceDef
    context: tuple[tuple[TraitType, Solved], ...]
    type_args: tuple[tuple[str, Type], ...] = ()


@dataclass(frozen=True, slots=True)
class Solved:
    """A solved goal: by the ``given`` that provides it, by ``instance``, or derived (neither).

    ``derived`` are the goals a derivation is composed from, each with how it was solved.
    """

    given: Given | None
    instance: InstanceUse | None = None
    derived: tuple[tuple[TraitType, Solved], ...] = ()


type _InstanceMatch = tuple[InstanceDef, dict[str, Type]]


@dataclass(frozen=True, slots=True)
class Unsolved:
    """Why a goal has no solution.

    ``goal`` is the goal that failed: a context goal of an instance, when that is what
    failed, then ``via`` is the chain of instances from the original goal down to it.
    ``instance_matches`` and ``constraints`` are the competing instances with their bindings
    and givens' applications, respectively, when the goal is ambiguous.
    """

    failure: GoalFailure
    goal: TraitType
    instance_matches: tuple[_InstanceMatch, ...] = ()
    constraints: tuple[TraitType, ...] = ()
    via: tuple[InstanceDef, ...] = ()

    @property
    def candidates(self) -> tuple[InstanceDef, ...]:
        """The distinct instance declarations among the matches."""
        return tuple({instance: None for instance, _ in self.instance_matches})


#: What a derived goal resolves to.
DERIVED = Solved(None)


def given_oracle(givens: Givens, table: TypeTable) -> BuiltinGiven:
    """Return the oracle telling which builtin traits *givens* provide."""
    return lambda typ, kind: bool(_providing(table.builtin_trait(kind, (typ,)), givens, table))


@dataclass(frozen=True, slots=True)
class GoalObstacle:
    """What keeps a builtin-trait goal from holding: a diagnostic clause, and the constraint
    entries on type variables that would remove it."""

    clause: str
    missing: tuple[tuple[BuiltinTrait, str], ...] = ()


def builtin_goal_obstacle(goal: TraitType, table: TypeTable, givens: Givens) -> GoalObstacle | None:
    """Return what keeps the builtin-trait *goal* from holding under *givens*, if it can say.

    ``Decodable`` per :func:`decoding_obstacle`, as is ``Parse``, which is derived from it. For
    ``Eq`` and ``Hashable``, the component that never has the trait, or a ``var`` field;
    ``None`` for a type variable lacking it, which a constraint on it repairs
    (:func:`fixing_type_vars`).
    """
    kind = cast(BuiltinTrait, table.builtin_trait_kind(goal))
    typ = goal.type_args[0]
    if kind in (BuiltinTrait.DECODABLE, BuiltinTrait.PARSE):
        return decoding_obstacle(typ, table, givens)
    match table.trait_culprit(typ, kind, given_oracle(givens, table)):
        case MutableField(typedef=typedef, field_name=name, through=through):
            clause = f"field '{name}' of '{qualified_decl_name(typedef)}' is declared 'var'"
        case NonDataField(leaf=leaf, through=through) if not isinstance(leaf, TypeVarType):
            clause = _never(leaf, kind)
        case NonDataLeaf(leaf=leaf) if not isinstance(leaf, TypeVarType):
            clause, through = _never(leaf, kind), ()
        case _:
            return None
    return GoalObstacle(reached_through(clause, through))


def _never(leaf: Type, kind: BuiltinTrait) -> str:
    return f"'{spell_bounded(leaf)}' is never {kind.value}"


def decoding_obstacle(typ: Type, table: TypeTable, givens: Givens) -> GoalObstacle | None:
    """Return what keeps *typ* from being ``Decodable`` under *givens*; ``None`` if it is.

    ``unit`` is, as the whole type. Otherwise *typ* needs a finite JSON schema
    (:meth:`~agnette.agl.semantics.type_table.TypeTable.no_finite_schema_message`) and a wire
    form, whose absence the culprit search under the ``Decodable`` policy
    (:meth:`~agnette.agl.semantics.type_table.TypeTable.representation_culprit`) explains. Every
    type variable *typ* mentions, a phantom argument's included, must be ``Decodable`` by a given.
    """
    if isinstance(typ, UnitType):
        return None
    oracle = given_oracle(givens, table)
    message = table.no_finite_schema_message(typ, use="a decoding target")
    if message is not None:
        return GoalObstacle(message.removesuffix("."))
    culprit = table.representation_culprit(typ, DataProperty.DECODABLE, oracle)
    if culprit is None:
        return None
    wire = WireObstacle.of(culprit)
    trait = wire.missing_trait
    if trait is None:
        return GoalObstacle(wire.describe())
    name = cast(TypeVarType, wire.leaf).name
    missing: tuple[tuple[BuiltinTrait, str], ...] = ((trait, name),)
    # A key variable must also be decodable, which a constraint on it alone would leave unsolved.
    if trait is BuiltinTrait.HASHABLE and not oracle(TypeVarType(name), BuiltinTrait.DECODABLE):
        missing += ((BuiltinTrait.DECODABLE, name),)
    return GoalObstacle(wire.describe(), missing)


def _derives(
    argument: Type,
    kind: BuiltinTrait,
    table: TypeTable,
    oracle: BuiltinGiven,
    *,
    allow_inference: bool = False,
) -> bool:
    """Whether *kind* can be derived from *argument* under the oracle's givens.

    An implied trait holds for every type. ``Parse`` is derived for a ``Decodable`` type.
    ``Decodable`` is :func:`~agnette.agl.semantics.type_table.satisfies` plus the rules that
    are not per-leaf. A bare type variable needs a given so its ``GivenEv`` is recorded.
    Even phantom arguments' variables must be ``Decodable``, and the schema must be finite.
    """
    if kind is BuiltinTrait.PARSE and isinstance(argument, TypeVarType):
        return implied_for(kind, argument, oracle)
    if kind.implied:
        return True
    if kind is BuiltinTrait.PARSE:
        kind = BuiltinTrait.DECODABLE
    if kind is BuiltinTrait.DECODABLE:
        if isinstance(argument, UnitType):
            return True
        if isinstance(argument, TypeVarType):
            # One reached through an alias is described under that name, from the variable's.
            return bool(argument.aliases) and oracle(TypeVarType(argument.name), kind)
    return satisfies(argument, kind, table, oracle, allow_inference=allow_inference) and (
        kind is not BuiltinTrait.DECODABLE
        or (
            all(oracle(TypeVarType(name), kind) for name in free_type_vars(argument))
            and table.has_finite_schema(argument)
        )
    )


def implied_for(kind: BuiltinTrait, variable: TypeVarType, oracle: BuiltinGiven) -> bool:
    """Whether *kind* is implied for the type variable *variable* under the oracle's givens.

    It is where every type has it, or where the givens entail what it needs: ``Parse``,
    where they make the variable ``Decodable``. Code then has *kind* for it unwritten.
    """
    return kind.implied or (kind is BuiltinTrait.PARSE and oracle(variable, BuiltinTrait.DECODABLE))


def _given_order(given: Given) -> tuple[int, tuple[SuperStep, ...]]:
    """Order givens by constraint entry, then supertrait path."""
    return given.entry, given.path


def _providing(goal: TraitType, givens: Givens, table: TypeTable) -> tuple[Given, ...]:
    """Return the paths providing *goal*, up to two per entry and application.

    A provided application is *goal* with none, some or all of its aliases expanded; aliases
    are ignored for a trait derived from structure.
    """
    definitions = table.traits_by_id()
    subtraits = _subtraits_index((given.trait.decl_id for given in givens.entries), definitions)
    relevant = _reachable_subtraits((goal.decl_id,), subtraits)
    ignoring = _ignores_aliases(goal, table)

    def accepts(application: TraitType) -> bool:
        return ignoring or _expands(goal.type_args, application.type_args)

    return tuple(
        match
        for given in givens.entries
        for match in _closure(given, definitions, goal, relevant, accepts, ignore_aliases=ignoring)
    )


def solve_goal(goal: TraitType, table: TypeTable, givens: Givens) -> Solved | Unsolved:
    """Resolve *goal* against the builtin derivation, *givens* and the instances.

    See the module docstring. Context solutions are shared within this resolution only.
    """
    return _solve_goal(goal, table, givens, None, {})


def matches_goal(goal: TraitType, table: TypeTable, givens: Givens) -> bool:
    """Whether a given provides *goal* or an instance head matches it, whatever its context."""
    return bool(_providing(goal, givens, table)) or any(
        head_matches(instance.head, instance.type_params, goal)
        for instance in table.instances_matching(goal.decl_id, goal.type_args[0])
    )


def _candidates(
    table: TypeTable, trait: DeclId, within: Container[ModuleId] | None
) -> Iterator[InstanceDef]:
    """Iterate *trait*'s instances declared in the modules *within*, all for ``None``."""
    return (
        instance
        for instance in table.instances_of(trait)
        if within is None or instance.module_id in within
    )


def _solve_goal(
    goal: TraitType,
    table: TypeTable,
    givens: Givens,
    within: Container[ModuleId] | None,
    memo: dict[TraitType, Solved],
) -> Solved | Unsolved:
    if any(contains_inference_var(arg) for arg in goal.type_args):
        return Unsolved(GoalFailure.UNKNOWN, goal)
    kind = table.builtin_trait_kind(goal)
    instantiable = kind is None or kind.accepts_instances

    def derives() -> bool:
        return kind is not None and _derives(
            goal.type_args[0], kind, table, given_oracle(givens, table)
        )

    if not instantiable:
        if derives():
            return DERIVED
        provided = _providing(goal, givens, table)
        if provided:
            return Solved(min(provided, key=_given_order))
    else:
        if (solved := _solve_by_candidate(goal, table, givens, within, memo)) is not None:
            return solved
        if derives():
            return _derived_solution(goal, kind, table, givens, within, memo)
    return Unsolved(GoalFailure.UNSATISFIED, goal)


def type_var_leaves(typ: Type, *, alias_args: bool = False) -> tuple[str, ...]:
    """Return the type variables of *typ* in evidence order."""
    return tuple(sorted(free_type_vars(typ, alias_args=alias_args)))


def _derived_solution(
    goal: TraitType,
    kind: BuiltinTrait | None,
    table: TypeTable,
    givens: Givens,
    within: Container[ModuleId] | None,
    memo: dict[TraitType, Solved],
) -> Solved | Unsolved:
    """Solve the parts the derivation of *goal*, of a trait accepting instances, is built from.

    Derived ``Show`` of a type is composed from that of each type variable it mentions, derived
    ``Complete`` of an optional from that of its value type, whose candidates it offers. A bare
    type variable and any other type have no parts. Derived ``Parse`` reads by the type's
    descriptor, its ``Decodable`` part.
    """
    argument = goal.type_args[0]
    wanted: tuple[TraitType, ...] = ()
    if kind is BuiltinTrait.PARSE:
        wanted = (table.builtin_trait(BuiltinTrait.DECODABLE, goal.type_args),)
    elif kind is BuiltinTrait.SHOW and not isinstance(argument, TypeVarType):
        wanted = tuple(
            replace(goal, type_args=(TypeVarType(name),)) for name in type_var_leaves(argument)
        )
    elif (
        kind is BuiltinTrait.COMPLETE
        and (value := optional_value_type(argument)) is not None
        and optional_value_type(value) is None
    ):
        wanted = (replace(goal, type_args=(value,)),)
    parts: list[tuple[TraitType, Solved]] = []
    for part in wanted:
        solved = _solve_goal(part, table, givens, within, memo)
        if isinstance(solved, Unsolved):
            return solved
        parts.append((part, solved))
    return Solved(None, derived=tuple(parts)) if parts else DERIVED


type _Candidate = tuple[tuple[Type, ...], Given | _InstanceMatch]


def _strictly_less_expanded(other: tuple[Type, ...], arguments: tuple[Type, ...]) -> bool:
    return _expands(other, arguments) and not _expands(arguments, other)


def _best_candidate(
    goal: TraitType, table: TypeTable, givens: Givens, within: Container[ModuleId] | None
) -> Solved | Unsolved | _InstanceMatch | None:
    """Pick the given or instance needing the least expansion of *goal*; ``None`` if none does.

    A given solves the goal outright; an instance comes with the head's bindings.
    """
    supplied = _providing(goal, givens, table)
    matching = [
        (instance, matches)
        for instance in table.instances_matching(goal.decl_id, goal.type_args[0])
        if within is None or instance.module_id in within
        if (matches := match_heads(instance.head, instance.type_params, goal)) is not None
    ]

    def witnesses() -> Iterator[_Candidate]:
        for given in supplied:
            yield given.trait.type_args, given
        for instance, matches in matching:
            for bindings in matches.witnesses():
                yield substitute(instance.head, bindings).type_args, (instance, bindings)

    def improve(candidate: _Candidate) -> _Candidate:
        # Improvement is transitive, so a source that cannot improve the current match
        # cannot improve a later one either. Each source offers a locally maximal match.
        arguments, found = candidate
        for given in supplied:
            if _strictly_less_expanded(given.trait.type_args, arguments):
                arguments, found = given.trait.type_args, given
        for instance, matches in matching:
            if not isinstance(found, Given) and found[0] == instance:
                continue
            if (bindings := matches.covering(arguments)) is not None:
                better = substitute(instance.head, bindings).type_args
                if not _expands(arguments, better):
                    arguments, found = better, (instance, bindings)
        return arguments, found

    # Keep globally maximal witnesses; two distinct matches per instance suffice to diagnose it.
    least: list[_Candidate] = []
    pool = TypePool()
    known: set[tuple[tuple[Type | InternedTypeId, ...], Given | InstanceDef]] = set()
    counts: dict[InstanceDef, int] = {}
    for witness in witnesses():
        if any(_strictly_less_expanded(other, witness[0]) for other, _ in least):
            continue
        arguments, found = improve(witness)
        source = found if isinstance(found, Given) else found[0]
        key = tuple(map(pool.exact_key, arguments)), source
        if key in known:
            continue
        known.add(key)
        if isinstance(source, InstanceDef):
            count = counts.get(source, 0)
            if count == 2:
                continue
            counts[source] = count + 1
        least.append((arguments, found))
    if not least:
        return None
    provided = [found for _, found in least if isinstance(found, Given)]
    instances = [found for _, found in least if not isinstance(found, Given)]
    # Several left standing may agree on the expansion, or be incomparable.
    if all(_expands(least[0][0], arguments) for arguments, _ in least):
        if provided and (table.builtin_trait_kind(goal) is not None or len(provided) == 1):
            return Solved(min(provided, key=_given_order))
        if provided:
            instances = []  # They lose to givens needing as much.
        elif len(instances) == 1:
            return instances[0]
    return Unsolved(
        GoalFailure.AMBIGUOUS,
        goal,
        instance_matches=tuple(instances),
        constraints=tuple(given.trait for given in provided),
    )


def _solve_by_candidate(
    goal: TraitType,
    table: TypeTable,
    givens: Givens,
    within: Container[ModuleId] | None,
    memo: dict[TraitType, Solved],
) -> Solved | Unsolved | None:
    """Solve *goal* by its best candidate, and an instance's context goals; ``None`` without one."""
    best = _best_candidate(goal, table, givens, within)
    if not isinstance(best, tuple):
        return best
    instance, bindings = best
    context = []
    for spec in instance.context:
        required = substitute(spec.trait, bindings)
        result = memo.get(required)
        if result is None:
            resolved = _solve_goal(required, table, givens, within, memo)
            if isinstance(resolved, Unsolved):
                return replace(resolved, via=(instance, *resolved.via))
            memo[required] = result = resolved
        context.append((required, result))
    return Solved(None, InstanceUse(instance, tuple(context), tuple(bindings.items())))


class Applicability(enum.Enum):
    """Whether a trait applies to a receiver: for sure, or only once its unknowns are fixed."""

    NO = "no"
    POSSIBLY = "possibly"
    DEFINITELY = "definitely"


def _given_covers_receiver(
    target: DeclId, receiver: Type, givens: Givens, table: TypeTable, *, unknowns: bool
) -> bool:
    """Find a compatible given, expanding only relevant receiver argument specializations."""
    definitions = table.traits_by_id()
    can_reach = _argument_filter(
        target, (receiver,), definitions, unknowns=unknowns, aliases=not unknowns
    )
    needed = _argument_dependencies(target, (0,), definitions)
    seen: set[tuple[DeclId, tuple[Type | InternedTypeId, ...]]] = set()
    pool = TypePool()

    type Receiver = tuple[DeclId, tuple[Type, ...], tuple[int, ...]]

    def roots() -> Iterator[Receiver]:
        for given in givens.entries:
            trait = given.trait
            if (indices := needed(trait.decl_id)) is not None:
                yield trait.decl_id, tuple(trait.type_args[i] for i in indices), indices

    def edges(decl_id: DeclId, subst: Mapping[str, Type]) -> Iterator[Receiver]:
        for edge in definitions[decl_id].supertraits:
            if (child := needed(edge.decl_id)) is not None:
                yield (
                    edge.decl_id,
                    tuple(substitute(edge.type_args[i], subst) for i in child),
                    child,
                )

    pending = [roots()]
    while pending:
        item = next(pending[-1], None)
        if item is None:
            pending.pop()
            continue
        decl_id, args, indices = item
        key = decl_id, args if unknowns else tuple(map(pool.exact_key, args))
        if key in seen:
            continue
        seen.add(key)
        params = definitions[decl_id].type_params
        subst = {params[i]: arg for i, arg in zip(indices, args, strict=True)}
        if not can_reach(decl_id, subst.items()):
            continue
        if decl_id == target:
            return True
        pending.append(edges(decl_id, subst))
    return False


def trait_applicability(
    trait: DeclId,
    receiver: Type,
    table: TypeTable,
    givens: Givens,
    within: Container[ModuleId] | None,
) -> Applicability:
    """Whether the trait *trait* applies to *receiver*, the receiver of its methods.

    A user trait applies when a given, supertrait closure included, or an instance declared in
    the modules *within* (all for ``None``) has *receiver* as the first argument of its trait
    application; if matching requires solving inference variables in *receiver*, it applies only
    possibly. So does a builtin trait that accepts instances, whose goal then reports an
    instance's unmet context. Otherwise a builtin trait applies when its goal is solved, or
    possibly when its structure or a given could satisfy it once the receiver's unknowns are
    fixed.
    """
    definition = table.traits_by_id()[trait]
    kind = definition.builtin
    instantiable = kind is None or kind.accepts_instances
    if instantiable:
        passes = [(False, Applicability.DEFINITELY)]
        if contains_inference_var(receiver):
            passes.append((True, Applicability.POSSIBLY))
        for unknowns, applicability in passes:
            if any(
                head_covers_receiver(
                    instance.head, instance.type_params, receiver, unknowns=unknowns
                )
                for instance in _candidates(table, trait, within)
            ) or _given_covers_receiver(trait, receiver, givens, table, unknowns=unknowns):
                return applicability
    if kind is None:
        return Applicability.NO
    result = _solve_goal(definition.handle((receiver,)), table, givens, within, {})
    if isinstance(result, Solved):
        return Applicability.DEFINITELY
    if result.failure is GoalFailure.UNKNOWN and (
        _derives(receiver, kind, table, given_oracle(givens, table), allow_inference=True)
        or (
            not instantiable
            and _given_covers_receiver(trait, receiver, givens, table, unknowns=True)
        )
    ):
        return Applicability.POSSIBLY
    return Applicability.NO


def owning_enum_widenings(
    goal: TraitType, table: TypeTable, givens: Givens, within: Container[ModuleId] | None
) -> tuple[tuple[int, RecordType, EnumType], ...]:
    """Return the enum member records among *goal*'s arguments with an owning enum that solves it.

    Each entry is the argument's index, the member record and the enum.

    A trait goal is solved at the type a function is instantiated at, so a member record
    argument does not borrow an instance or a given of its enum: instantiating at that enum
    instead is what makes the goal hold. Only a nameable enum (current, with nameable
    arguments) whose parameters the member fixes is offered, solved with the instances
    declared in the modules *within* (all for ``None``).
    """
    widenings = []
    for index, argument in enumerate(goal.type_args):
        if not isinstance(argument, RecordType):
            continue
        for enum_def, bindings in table.owning_enums_for_selection(argument):
            if not table.is_current(enum_def):
                continue
            if not all(name in bindings for name in enum_def.type_params):
                continue
            widened = enum_def.enum_handle(tuple(bindings[name] for name in enum_def.type_params))
            if not table.is_nameable(widened):
                continue
            type_args = (*goal.type_args[:index], widened, *goal.type_args[index + 1 :])
            widened_goal = replace(goal, type_args=type_args)
            if isinstance(_solve_goal(widened_goal, table, givens, within, {}), Solved):
                widenings.append((index, argument, widened))
    return tuple(widenings)


def goal_may_hold(goal: TraitType, table: TypeTable, givens: Givens) -> bool:
    """Whether *goal* is solved, or still awaits an unsolved argument that may solve it."""
    result = solve_goal(goal, table, givens)
    return isinstance(result, Solved) or result.failure is GoalFailure.UNKNOWN


def fixing_type_vars(goal: TraitType, table: TypeTable, givens: Givens) -> tuple[str, ...]:
    """Return the type variables of *goal* the declaration could constrain to solve it.

    The variables lacking ``goal``'s trait among *givens*, sorted, when giving
    each that trait makes the goal solvable; empty when nothing would help (a
    single-argument goal only).
    """
    if len(goal.type_args) != 1:
        return ()
    lacking = tuple(
        name
        for name in sorted(free_type_vars(goal))
        if isinstance(
            solve_goal(replace(goal, type_args=(TypeVarType(name),)), table, givens), Unsolved
        )
    )
    if not lacking:
        return ()
    added = givens_of(
        [ConstraintSpec(replace(goal, type_args=(TypeVarType(name),))) for name in lacking], table
    )
    offset = 1 + max((given.entry for given in givens.entries), default=-1)
    extended = Givens(
        givens.entries
        + tuple(replace(given, entry=given.entry + offset) for given in added.entries)
    )
    return lacking if isinstance(solve_goal(goal, table, extended), Solved) else ()


@dataclass(frozen=True, slots=True)
class InheritedMembers:
    """The applications declaring a trait's inherited members, over the trait's parameters.

    ``declaring`` maps each member name to its first declarer in depth-first supertrait
    order. ``clash`` names a member two distinct applications declare -- two supertraits,
    or two applications of one (``Base[A]`` and ``Base[array[A]]``) -- with both; one
    application reached along several paths is no clash.
    """

    declaring: Mapping[str, TraitType]
    clash: tuple[str, TraitType, TraitType] | None


class InheritedMemberIndex:
    """Memoized :class:`InheritedMembers` of one table's traits.

    A trait instantiates its direct supertraits' entries instead of walking its supertrait
    closure, so indexing every trait costs supertrait edges times member names.
    """

    def __init__(self, table: TypeTable) -> None:
        self._table = table
        self._definitions = table.traits_by_id()
        self._pool = TypePool()
        self._memo: dict[DeclId, InheritedMembers] = {}

    def of(self, trait: TraitDef) -> InheritedMembers:
        """Return *trait*'s entry, indexing its supertraits first (they form no cycle)."""
        pending = [trait.decl_node_id]
        while pending:
            decl_id = pending[-1]
            if decl_id in self._memo:
                pending.pop()
                continue
            definition = self._definitions[decl_id]
            missing = [s.decl_id for s in definition.supertraits if s.decl_id not in self._memo]
            if missing:
                pending.extend(missing)
                continue
            self._memo[decl_id] = self._collect(definition)
            pending.pop()
        return self._memo[trait.decl_node_id]

    def _collect(self, trait: TraitDef) -> InheritedMembers:
        declaring: dict[str, TraitType] = {}
        keys: dict[str, tuple[DeclId, tuple[InternedTypeId, ...]]] = {}
        clash: tuple[str, TraitType, TraitType] | None = None
        for supertrait in _supertraits(trait.generic_handle(), self._table):
            definition = self._definitions[supertrait.decl_id]
            arguments = dict(zip(definition.type_params, supertrait.type_args, strict=True))
            supplied = [(member.name, supertrait) for member in definition.members]
            supplied.extend(
                (name, substitute(application, arguments))
                for name, application in self._memo[supertrait.decl_id].declaring.items()
            )
            for name, application in supplied:
                key = (
                    application.decl_id,
                    tuple(self._pool.identity(self._pool.intern(a)) for a in application.type_args),
                )
                earlier = keys.setdefault(name, key)
                if earlier == key:
                    declaring.setdefault(name, application)
                elif clash is None:
                    clash = (name, declaring[name], application)
        return InheritedMembers(declaring, clash)


def find_trait_member(
    trait: TraitDef, name: str, table: TypeTable
) -> tuple[TraitType, tuple[SuperStep, ...], TraitMember] | GoalFailure | None:
    """Find member *name* of *trait* or of its supertrait closure.

    Return the application declaring it (over *trait*'s own parameters), the projection
    from a value of *trait* to a value of that application, and the member; ``None`` if
    there is none. The trait's own members come first; trait declaration rejects a name
    two supertraits supply differently. Like a given, the declaring application must
    be reached along one supertrait path, else the result is ``GoalFailure.AMBIGUOUS``.
    """
    start = Given(trait.generic_handle(), 0)
    definitions = table.traits_by_id()
    subtraits = _subtraits_index((trait.decl_node_id,), definitions)
    targets = {
        decl_id
        for decl_id in subtraits
        if any(member.name == name for member in definitions[decl_id].members)
    }
    closure = _closure(start, definitions, targets, _reachable_subtraits(targets, subtraits))
    if closure:
        given = closure[0]
        declaring = definitions[given.trait.decl_id]
        member = next(member for member in declaring.members if member.name == name)
        relevant = _reachable_subtraits((given.trait.decl_id,), subtraits)
        if len(_closure(start, definitions, given.trait, relevant)) > 1:
            return GoalFailure.AMBIGUOUS
        return given.trait, given.path, member
    return None


def _identity(decl_id: DeclId) -> DeclId:
    return decl_id


def _trait_identity(trait: TraitDef) -> DeclId:
    return trait.decl_node_id


def supertrait_cycle(traits: Sequence[TraitDef]) -> tuple[TraitDef, ...]:
    """Return the traits on a supertrait cycle, ordered by declaration identity; empty if none."""
    by_id: dict[DeclId, TraitDef] = {trait.decl_node_id: trait for trait in traits}
    edges = {
        trait.decl_node_id: tuple(
            super_trait.decl_id for super_trait in trait.supertraits if super_trait.decl_id in by_id
        )
        for trait in traits
    }
    cyclic: list[TraitDef] = []
    for component in sccs(edges, key=_identity):
        if is_cycle(component, edges):
            cyclic.extend(by_id[decl_id] for decl_id in component)
    return tuple(sorted(cyclic, key=_trait_identity))
