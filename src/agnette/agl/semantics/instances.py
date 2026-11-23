"""Instance heads: size, variable occurrence, unification and the Paterson conditions.

An instance's context may only mention trait applications that are smaller than its
head, with no variable occurring more often than in the head, so resolution terminates.
Two instances whose heads unify (after renaming their variables apart) overlap. A goal
is matched against a head one way: only the head's own parameters are bound.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass

from agnette.agl.semantics.type_table import ConstraintSpec
from agnette.agl.semantics.types import (
    TraitType,
    Type,
    TypeVarType,
    free_type_vars,
    iter_type,
    match_type_template,
    types_can_unify,
)

__all__ = [
    "PatersonViolation",
    "first_paterson_violation",
    "head_covers_receiver",
    "heads_equivalent",
    "heads_overlap",
    "match_head",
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
    stands for a variable of the other.
    """
    return types_can_unify(
        left, right, left_params=free_type_vars(left), right_params=free_type_vars(right)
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


def match_head(
    head: TraitType, parameters: Collection[str], goal: TraitType
) -> dict[str, Type] | None:
    """Return what *parameters* stand for when *head* is the trait application *goal*, if it is.

    One-way matching: a variable of *goal* is a constant, equal only to itself, so
    ``Show[A]`` for a rigid ``A`` matches ``instance[B] Show[B]`` but not ``Show[int]``.
    """
    match = match_type_template(head, goal, parameters, require_all_bound=False)
    return None if match is None else dict(match.bindings)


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
        return types_can_unify(template, receiver, left_params=parameters)
    return match_type_template(template, receiver, parameters, require_all_bound=False) is not None
