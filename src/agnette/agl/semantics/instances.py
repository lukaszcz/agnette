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
from typing import Literal

from agnette.agl.semantics.type_table import ConstraintSpec
from agnette.agl.semantics.types import (
    TraitType,
    Type,
    TypeVarType,
    UnitType,
    iter_type,
    replace_type_children,
    substitute,
    type_children,
)

__all__ = [
    "PatersonViolation",
    "first_paterson_violation",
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
    kind: Literal["size", "occurrence"]
    variable: str | None = None


def first_paterson_violation(
    head: TraitType, context: Sequence[ConstraintSpec]
) -> PatersonViolation | None:
    """Return the first context entry that is not smaller than *head* or repeats a variable more."""
    head_size = _size(head)
    head_occurrences = _occurrences(head)
    for index, entry in enumerate(context):
        if _size(entry.trait) >= head_size:
            return PatersonViolation(index, "size")
        excess = next(
            (
                name
                for name, count in _occurrences(entry.trait).items()
                if count > head_occurrences[name]
            ),
            None,
        )
        if excess is not None:
            return PatersonViolation(index, "occurrence", excess)
    return None


def _shell(part: Type, children: tuple[Type, ...]) -> Type:
    """Return *part* with every child replaced by ``unit``: its constructor alone."""
    return replace_type_children(part, tuple(UnitType() for _ in children))


def _resolve(part: Type, bindings: dict[str, Type]) -> Type:
    """Follow *part*, a bound variable, to what it stands for."""
    while isinstance(part, TypeVarType) and part.name in bindings:
        part = bindings[part.name]
    return part


def _occurs(name: str, part: Type, bindings: dict[str, Type]) -> bool:
    part = _resolve(part, bindings)
    if isinstance(part, TypeVarType):
        return part.name == name
    return any(_occurs(name, child, bindings) for child in type_children(part))


def _unify(left: Type, right: Type, bindings: dict[str, Type]) -> bool:
    left, right = _resolve(left, bindings), _resolve(right, bindings)
    if left == right:
        return True
    for variable, other in ((left, right), (right, left)):
        if isinstance(variable, TypeVarType):
            if _occurs(variable.name, other, bindings):
                return False
            bindings[variable.name] = other
            return True
    left_children, right_children = type_children(left), type_children(right)
    return (
        len(left_children) == len(right_children)
        and _shell(left, left_children) == _shell(right, right_children)
        and all(_unify(a, b, bindings) for a, b in zip(left_children, right_children, strict=True))
    )


def _renamed(head: TraitType, suffix: str) -> TraitType:
    """Return *head* with each of its type variables renamed by appending *suffix*."""
    names = {part.name for part in iter_type(head) if isinstance(part, TypeVarType)}
    return substitute(head, {name: TypeVarType(name + suffix) for name in names})


def heads_overlap(left: TraitType, right: TraitType) -> bool:
    """Whether some trait application is an instance of both *left* and *right*.

    The heads' type variables are renamed apart first, so a variable of one never
    stands for a variable of the other.
    """
    return _unify(_renamed(left, "#1"), _renamed(right, "#2"), {})


def _match(
    pattern: Type, target: Type, parameters: Collection[str], bindings: dict[str, Type]
) -> bool:
    if isinstance(pattern, TypeVarType) and pattern.name in parameters:
        return bindings.setdefault(pattern.name, target) == target
    pattern_children, target_children = type_children(pattern), type_children(target)
    return (
        len(pattern_children) == len(target_children)
        and _shell(pattern, pattern_children) == _shell(target, target_children)
        and all(
            _match(a, b, parameters, bindings)
            for a, b in zip(pattern_children, target_children, strict=True)
        )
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
    bindings: dict[str, Type] = {}
    return bindings if _match(head, goal, parameters, bindings) else None
