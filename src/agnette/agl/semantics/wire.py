"""Wire obstacles: why a type has no JSON wire form a decoder can read.

Whether a type has one is :func:`~agnette.agl.semantics.type_table.satisfies` for
``Decodable``; the culprit search under that trait's policy
(:meth:`~agnette.agl.semantics.type_table.TypeTable.representation_culprit`) finds what a
failing type lacks, and :class:`WireObstacle` is that culprit as a diagnostic.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import assert_never

from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.semantics.type_table import (
    BadDictKey,
    BadDictKeyField,
    BadKeyArgument,
    JsonRepresentationCulprit,
    NonDataField,
    NonDataLeaf,
    Through,
)
from agnette.agl.semantics.types import ExceptionType, Type, TypeVarType, spell_bounded

__all__ = ["ObstacleKind", "WireObstacle", "reached_through"]


class ObstacleKind(enum.Enum):
    """What keeps a type from having a wire form."""

    NO_WIRE_FORM = "no_wire_form"  # a leaf with none, or a type variable lacking ``Decodable``
    NOT_HASHABLE = "not_hashable"  # a dict key that is not ``Hashable``


@dataclass(frozen=True, slots=True)
class WireObstacle:
    """What a type lacks to have a wire form.

    ``leaf`` is the culprit type; for ``NOT_HASHABLE``, the dict key (or the type argument
    supplying one) that is not ``Hashable``. ``through`` lists
    the declaration fields that reach it as ``(field name, owner type)``, innermost first.
    """

    leaf: Type
    kind: ObstacleKind
    through: Through = ()

    @classmethod
    def of(cls, culprit: JsonRepresentationCulprit) -> WireObstacle:
        """The obstacle a culprit of the ``Decodable`` search stands for."""
        match culprit:
            case NonDataLeaf(leaf=leaf):
                return cls(leaf, ObstacleKind.NO_WIRE_FORM)
            case NonDataField(leaf=leaf, through=through):
                return cls(leaf, ObstacleKind.NO_WIRE_FORM, through)
            case BadDictKey(key_type=key):
                return cls(key, ObstacleKind.NOT_HASHABLE)
            case BadDictKeyField(key_type=key, through=through):
                return cls(key, ObstacleKind.NOT_HASHABLE, through)
            case BadKeyArgument(argument=argument, through=through):
                return cls(argument, ObstacleKind.NOT_HASHABLE, through)
            case _ as unreachable:  # pragma: no cover
                assert_never(unreachable)

    @property
    def missing_trait(self) -> BuiltinTrait | None:
        """The trait a constraint on the culprit type variable would supply, if it is one."""
        if not isinstance(self.leaf, TypeVarType):
            return None
        return (
            BuiltinTrait.HASHABLE
            if self.kind is ObstacleKind.NOT_HASHABLE
            else BuiltinTrait.DECODABLE
        )

    def describe(self) -> str:
        """Render the obstacle as a diagnostic clause."""
        match self.kind:
            case ObstacleKind.NOT_HASHABLE:
                text = f"'{spell_bounded(self.leaf)}' is not Hashable, so it cannot be a dict key"
            case ObstacleKind.NO_WIRE_FORM if isinstance(self.leaf, TypeVarType):
                text = (
                    f"type variable '{self.leaf!r}' may stand for a type with no JSON "
                    "representation"
                )
            case ObstacleKind.NO_WIRE_FORM if isinstance(self.leaf, ExceptionType):
                # An exception may encode to JSON; no exception decodes.
                text = f"exception '{spell_bounded(self.leaf)}' cannot be decoded"
            case ObstacleKind.NO_WIRE_FORM:
                text = f"'{spell_bounded(self.leaf)}' has no JSON representation"
            case _ as unreachable:  # pragma: no cover
                assert_never(unreachable)
        return reached_through(text, self.through)


def reached_through(text: str, through: Through) -> str:
    """Append to the clause *text* the declaration fields *through* that reach its subject."""
    if not through:
        return text
    path = ", ".join(f"field '{name}' of '{spell_bounded(owner)}'" for name, owner in through)
    return f"{text} (reached through {path})"
