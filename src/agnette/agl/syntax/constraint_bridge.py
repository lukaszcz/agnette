"""Reads a constraint entry as the structural bound it spells.

An entry is a bound only when it is ``Eq[P]`` or ``Hashable[P]`` with an
unqualified, unnamed trait and a bare type-parameter name ``P``; the trait is
recognized by spelling, like a contextual keyword.
"""

from __future__ import annotations

from agnette.agl.constraints import CONSTRAINT_SPELLINGS, ConstraintKind
from agnette.agl.syntax.nodes import Constraint
from agnette.agl.syntax.types import AppliedT, NameT

__all__ = ["constraint_bound"]


def constraint_bound(constraint: Constraint) -> tuple[ConstraintKind, str] | None:
    """Return *constraint* as ``(kind, argument name)``, or ``None`` if it is not a bound."""
    trait = constraint.trait
    if (
        constraint.name is not None
        or not isinstance(trait, AppliedT)
        or trait.qualifier is not None
        or len(trait.args) != 1
    ):
        return None
    (arg,) = trait.args
    kind = CONSTRAINT_SPELLINGS.get(trait.name)
    if kind is None or not isinstance(arg, NameT) or arg.qualifier is not None:
        return None
    return kind, arg.name
