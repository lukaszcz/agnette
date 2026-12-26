"""Instance heads: size, variable occurrence, unification and the Paterson conditions.

An instance's context may only mention trait applications that are smaller than its
head, with no variable occurring more often than in the head, so resolution terminates.
Two instances whose heads unify (after renaming their variables apart), aliases included,
overlap. A goal is matched against a head one way: only the head's own parameters are
bound, and the head so instantiated is the goal with none, some or all of its aliases
expanded (:func:`~agnette.agl.semantics.types.expands_to`).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass

from agnette.agl.semantics.type_table import ConstraintSpec
from agnette.agl.semantics.types import (
    AliasRef,
    InferenceVarType,
    TraitType,
    Type,
    TypeVarType,
    alias_declaration,
    child_pairs,
    expands_to,
    free_type_vars,
    iter_type,
    join_aliases,
    substitute,
    types_can_unify,
    with_aliases,
)

__all__ = [
    "PatersonViolation",
    "first_paterson_violation",
    "head_covers_receiver",
    "heads_equivalent",
    "heads_overlap",
    "match_head",
    "match_heads",
]


def _size(application: TraitType) -> int:
    """Return the number of type constructors and variables in *application*."""
    return sum(1 for _ in iter_type(application))


def _occurrences(application: TraitType) -> Counter[str]:
    """Return how often each type variable occurs in *application*."""
    return Counter(part.name for part in iter_type(application) if isinstance(part, TypeVarType))


@dataclass(frozen=True, slots=True)
class PatersonViolation:
    """A context entry that breaks a Paterson condition against its instance's head.

    ``entry`` indexes the context. ``variable`` is the type variable that occurs more
    often in the entry than in the head, or ``None`` when the entry is not smaller.
    """

    entry: int
    variable: str | None = None


def first_paterson_violation(
    head: TraitType, context: Sequence[ConstraintSpec]
) -> PatersonViolation | None:
    """Return the first context entry that is not smaller than *head* or repeats a variable more."""
    head_size = _size(head)
    head_occurrences = _occurrences(head)
    for index, entry in enumerate(context):
        if _size(entry.trait) >= head_size:
            return PatersonViolation(index)
        excess = next(
            (
                name
                for name, count in _occurrences(entry.trait).items()
                if count > head_occurrences[name]
            ),
            None,
        )
        if excess is not None:
            return PatersonViolation(index, excess)
    return None


def heads_overlap(left: TraitType, right: TraitType) -> bool:
    """Whether some trait application is an instance of both *left* and *right*.

    The heads' type variables are renamed apart first, so a variable of one never
    stands for a variable of the other. An alias of the whole application is ignored.
    """
    return types_can_unify(
        with_aliases(left, ()),
        with_aliases(right, ()),
        left_params=free_type_vars(left),
        right_params=free_type_vars(right),
        exact_aliases=True,
    )


def heads_equivalent(
    left: TraitType,
    left_parameters: Collection[str],
    right: TraitType,
    right_parameters: Collection[str],
) -> bool:
    """Whether *left* and *right* are the same trait application up to renaming their parameters."""
    return (
        match_head(left, left_parameters, right) is not None
        and match_head(right, right_parameters, left) is not None
    )


def _runs(
    chain: tuple[AliasRef, ...], aliases: tuple[AliasRef, ...]
) -> Iterator[tuple[int, list[tuple[Type, Type]]]]:
    """Find the runs of *aliases* naming those of *chain*, outermost first.

    Yield how many of *aliases* lead up to and include each, with its alias arguments paired.
    An empty *chain* is the one run before them all.
    """
    wanted = tuple(map(alias_declaration, chain))
    found = tuple(map(alias_declaration, aliases))
    for start in range(len(found) - len(wanted) + 1 if wanted else 1):
        end = start + len(wanted)
        if found[start:end] == wanted:
            yield (
                end,
                [
                    pair
                    for written, met in zip(chain, aliases[start:end])
                    for pair in zip(written.type_args, met.type_args)
                ],
            )


def _match(
    patterns: Sequence[Type], actuals: Sequence[Type], parameters: Collection[str]
) -> list[dict[str, Type]]:
    """Bind *parameters* so that each pattern is its actual type with some aliases expanded.

    A variable of an actual type is a constant. A parameter stands for the type as written;
    one occurring several times, for the closest common ancestor of the types it meets.
    """

    # No alias choice can reconcile incompatible structural uses of a parameter.
    if not types_can_unify(
        TraitType("", tuple(patterns)), TraitType("", tuple(actuals)), left_params=parameters
    ):
        return []

    # Fixed arguments cannot be changed by any choice of alias run.
    if any(
        not set(parameters).intersection(free_type_vars(pattern, alias_args=True))
        and not expands_to(actual, pattern)
        for pattern, actual in zip(patterns, actuals)
    ):
        return []

    def solve(
        pending: list[tuple[Type, Type]],
        bindings: dict[str, Type],
        seen: set[tuple[int, int]],
    ) -> Iterator[dict[str, Type]]:
        while pending:
            pattern, actual = pending.pop()
            # Repeated pairs impose the same constraints; keep choices local to each branch.
            key = id(pattern), id(actual)
            if key in seen:
                continue
            seen.add(key)
            if isinstance(pattern, TypeVarType) and pattern.name in parameters:
                # A run of the aliases the parameter is written through applies only with
                # its arguments and the rest of the match, so each run is tried in turn.
                runs = list(_runs(pattern.aliases, actual.aliases))
                if not runs:
                    return
                if len(runs) > 1:
                    for depth, arguments in runs:
                        trial = dict(bindings)
                        if meet(trial, pattern.name, actual, depth):
                            rest = [*pending, *reversed(arguments)]
                            yield from solve(rest, trial, seen.copy())
                    return
                depth, pairs = runs[0]
                if not meet(bindings, pattern.name, actual, depth):
                    return
            else:
                children = child_pairs(pattern, actual)
                if children is None:
                    return
                pairs = children
                for written, met in zip(reversed(pattern.aliases), reversed(actual.aliases)):
                    if alias_declaration(written) == alias_declaration(met):
                        pairs.extend(zip(written.type_args, met.type_args))
            pending.extend(reversed(pairs))
        # A join may leave fewer aliases than one occurrence wrote: check the instantiation.
        if all(
            expands_to(actual, substitute(pattern, bindings))
            for pattern, actual in zip(patterns, actuals)
        ):
            yield bindings

    def meet(bindings: dict[str, Type], name: str, actual: Type, depth: int) -> bool:
        bound = with_aliases(actual, actual.aliases[depth:])
        previous = bindings.setdefault(name, bound)
        if previous != bound:
            return False
        bindings[name] = join_aliases(previous, bound)
        return True

    best: list[tuple[tuple[Type, ...], dict[str, Type]]] = []
    for found in solve(list(reversed(list(zip(patterns, actuals)))), {}, set()):
        instantiated = tuple(substitute(part, found) for part in patterns)
        if any(all(map(expands_to, head, instantiated)) for head, _ in best):
            continue
        best = [
            (head, binding)
            for head, binding in best
            if not all(map(expands_to, instantiated, head))
        ]
        best.append((instantiated, found))
        if all(map(expands_to, instantiated, actuals)):
            break
    return [binding for _, binding in best]


def match_head(
    head: TraitType, parameters: Collection[str], goal: TraitType
) -> dict[str, Type] | None:
    """Return what *parameters* stand for when *head* applies to *goal*, of the same trait.

    One-way matching: a variable of *goal* is a constant, equal only to itself, so
    ``Show[A]`` for a rigid ``A`` matches ``instance[B] Show[B]`` but not ``Show[int]``.
    The instantiated head is *goal* with none, some or all of its aliases expanded; an
    alias of the whole application is ignored.
    """
    return next(iter(match_heads(head, parameters, goal)), None)


def match_heads(
    head: TraitType, parameters: Collection[str], goal: TraitType
) -> list[dict[str, Type]]:
    """Return the incomparable least-expanded matches of a head against a goal."""
    return _match(head.type_args, goal.type_args, parameters)


def head_covers_receiver(
    head: TraitType, parameters: Collection[str], receiver: Type, *, unknowns: bool = False
) -> bool:
    """Whether *receiver* is the first argument of *head* for some value of *parameters*.

    Only the first argument is matched: the trait's other arguments are fixed later,
    by the goal the receiver's method call raises. With *unknowns*, inference variables
    in *receiver* can also be bound, consistently across all their occurrences.
    """
    template = head.type_args[0]
    if unknowns:
        return types_can_unify(template, receiver, left_params=parameters) and _known_aliases_match(
            template, receiver, parameters
        )
    return bool(_match((template,), (receiver,), parameters))


def _known_aliases_match(pattern: Type, actual: Type, parameters: Collection[str]) -> bool:
    """Prune incompatible known aliases while leaving unknown subtrees open."""
    if isinstance(actual, InferenceVarType):
        return True
    if len(pattern.aliases) > len(actual.aliases):
        return False
    for written, met in zip(reversed(pattern.aliases), reversed(actual.aliases)):
        if alias_declaration(written) != alias_declaration(met) or not all(
            _known_aliases_match(a, b, parameters) for a, b in zip(written.type_args, met.type_args)
        ):
            return False
    if isinstance(pattern, TypeVarType) and pattern.name in parameters:
        return True
    pairs = child_pairs(pattern, actual)
    return pairs is not None and all(_known_aliases_match(a, b, parameters) for a, b in pairs)
