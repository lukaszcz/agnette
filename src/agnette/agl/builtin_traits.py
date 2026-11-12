"""The builtin traits (`Eq`, `Hashable`, `Decodable`), shared vocabulary leaf.

A builtin trait is a ``builtin trait`` declaration, wherever it is declared
(like every builtin contract), whose bare name is one :class:`BuiltinTrait`
spells (see :func:`builtin_trait_of`). Like
``zones``/``keywords``, this is a dependency-free leaf so ``scope`` (classifying
a constraint entry's trait) and ``semantics`` (interpreting the structural
derivation, see ``semantics.type_table.satisfies``) can import it without importing
each other.
"""

from __future__ import annotations

import enum
from typing import Protocol

__all__ = [
    "BuiltinTrait",
    "builtin_trait_of",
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

    @property
    def structural(self) -> bool:
        """Whether the trait is derived from a type's structure (``Eq``, ``Hashable``)."""
        return self is not BuiltinTrait.DECODABLE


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
