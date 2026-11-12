"""The builtin traits (`Eq`, `Hashable`, `Decodable`), shared vocabulary leaf.

A builtin trait is a ``builtin trait`` declaration, wherever it is declared
(like every builtin contract), whose bare name is one :class:`BuiltinTrait`
spells (see :func:`builtin_trait_of`). Like
``zones``/``keywords``, this is a dependency-free leaf so ``scope`` (classifying
a constraint entry's trait) and ``semantics`` (interpreting the structural
bounds, see ``semantics.type_table.satisfies``) can import it without importing
each other.
"""

from __future__ import annotations

import enum
from collections.abc import Mapping
from typing import Protocol

__all__ = [
    "BuiltinTrait",
    "ConstraintBounds",
    "builtin_trait_of",
    "close_constraints",
    "strongest_constraint",
]


class BuiltinTrait(enum.Enum):
    """A host-known trait, valued by its declared name."""

    EQ = "Eq"
    HASHABLE = "Hashable"
    DECODABLE = "Decodable"

    @classmethod
    def named(cls, name: str) -> BuiltinTrait | None:
        """Return the builtin trait named *name*, if any."""
        return next((trait for trait in cls if trait.value == name), None)


class _TraitDeclaration(Protocol):
    """What :func:`builtin_trait_of` reads of a ``TraitDef``."""

    @property
    def name(self) -> str: ...

    @property
    def is_builtin(self) -> bool: ...


def builtin_trait_of(declaration: _TraitDeclaration) -> BuiltinTrait | None:
    """Return the builtin trait *declaration* is: a ``builtin trait`` bearing its name.

    The one identity rule; ``None`` for a user trait and for a ``builtin trait``
    no host trait is named like.
    """
    return BuiltinTrait.named(declaration.name) if declaration.is_builtin else None


#: In-scope type variables' constraints, by name — what a bare type variable
#: needs to satisfy ``semantics.type_table.satisfies``.
#: An absent name has no bound and satisfies neither; ``None`` in place of this
#: mapping instead means open-world mode, where a type variable anywhere
#: (along with the bottom and inference-variable types) counts as satisfied.
ConstraintBounds = Mapping[str, frozenset[BuiltinTrait]]


def close_constraints(traits: frozenset[BuiltinTrait]) -> frozenset[BuiltinTrait]:
    """Return *traits* closed under implication: ``Hashable`` implies ``Eq``."""
    if BuiltinTrait.HASHABLE in traits:
        return traits | {BuiltinTrait.EQ}
    return traits


#: Every structural trait, strongest first: each implies all that follow it (see
#: :func:`close_constraints`).
_STRENGTH_ORDER = (BuiltinTrait.HASHABLE, BuiltinTrait.EQ)


def strongest_constraint(traits: frozenset[BuiltinTrait]) -> BuiltinTrait:
    """Return the strongest structural trait in the non-empty *traits*.

    It implies every other trait of an implication-closed set, so checking it
    alone decides the set and a diagnostic names the real obstacle.
    """
    return next(trait for trait in _STRENGTH_ORDER if trait in traits)
