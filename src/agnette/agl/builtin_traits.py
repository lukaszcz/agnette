"""The builtin traits (`Eq`, `Hashable`, `Decodable`, `Show`, `Complete`, `Parse`), shared
vocabulary leaf.

A builtin trait is a ``builtin trait`` declaration, wherever it is declared
(like every builtin contract), whose bare name is one :class:`BuiltinTrait`
spells (see :func:`builtin_trait_of`). What a program may do with each one is told
by its properties, never by its being builtin. Like
``zones``/``keywords``, this is a dependency-free leaf so ``scope`` (classifying
a constraint entry's trait) and ``semantics`` (interpreting the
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
    SHOW = "Show"
    COMPLETE = "Complete"
    PARSE = "Parse"

    @classmethod
    def named(cls, name: str) -> BuiltinTrait | None:
        """Return the builtin trait named *name*, if any."""
        return next((trait for trait in cls if trait.value == name), None)

    @property
    def erased(self) -> bool:
        """Whether a constraint on the trait carries no run-time evidence (``Eq``, ``Hashable``)."""
        return self in (BuiltinTrait.EQ, BuiltinTrait.HASHABLE)

    @property
    def has_members(self) -> bool:
        """Whether a ``builtin trait`` declaration of it declares members."""
        return self in (BuiltinTrait.SHOW, BuiltinTrait.COMPLETE, BuiltinTrait.PARSE)

    @property
    def accepts_instances(self) -> bool:
        """Whether source may declare instances of it and supply its evidence."""
        return self in (BuiltinTrait.SHOW, BuiltinTrait.COMPLETE, BuiltinTrait.PARSE)

    @property
    def implied(self) -> bool:
        """Whether every type has it, so constraints on it are optional.

        Its members are selected on a receiver only when nothing else applies, and the
        context of its instances may name only traits with this property.
        """
        return self in (BuiltinTrait.SHOW, BuiltinTrait.COMPLETE)

    @property
    def arity(self) -> int:
        """The number of type parameters a ``builtin trait`` declaration of it must have."""
        return 1

    @property
    def supertraits(self) -> tuple[BuiltinTrait, ...]:
        """The builtin traits a declaration of it must extend (each at its own parameter)."""
        return (BuiltinTrait.EQ,) if self is BuiltinTrait.HASHABLE else ()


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
