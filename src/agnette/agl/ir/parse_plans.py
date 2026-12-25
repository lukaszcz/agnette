"""Parse plans: where, within a type, a text is read by the ``parse`` of the slot's own type.

A plan mirrors the decode schema of the type read; a node of ``None`` reads the derived way,
so does everything a plan does not mention. A plan is a graph of *definitions*, one per type
reached, aliases included: the node of the type's structure and the definitions it refers to.
:class:`ParseRef` and :class:`ParseSlot` index those of their own definition.
"""

from __future__ import annotations

from dataclasses import dataclass

from agnette.agl.ir.ids import NominalId

__all__ = [
    "ParseArray",
    "ParseDict",
    "ParseFields",
    "ParseNode",
    "ParseRef",
    "ParseSlot",
    "ParseVariants",
]


@dataclass(frozen=True, slots=True)
class ParseSlot:
    """A text here is read by the ``Parse`` value of definition *slot*; other data, as its
    type derives.
    """

    slot: int


@dataclass(frozen=True, slots=True)
class ParseArray:
    """An array whose elements read by *element*."""

    element: ParseNode


@dataclass(frozen=True, slots=True)
class ParseDict:
    """A dict whose keys read by *key* and values by *value*."""

    key: ParseNode | None
    value: ParseNode | None


@dataclass(frozen=True, slots=True)
class ParseFields:
    """A record whose named fields read by their nodes."""

    fields: tuple[tuple[str, ParseNode], ...]


@dataclass(frozen=True, slots=True)
class ParseVariants:
    """An enum whose members read their fields as given."""

    variants: tuple[tuple[NominalId, ParseFields], ...]


@dataclass(frozen=True, slots=True)
class ParseRef:
    """The structure of definition *definition*."""

    definition: int


ParseNode = ParseSlot | ParseArray | ParseDict | ParseFields | ParseVariants | ParseRef
