"""Wire serializability: whether a type has a JSON wire form a decoder can read.

The scalars, ``array``, ``dict`` (with a ``Hashable`` key), non-opaque records and enums
whose fields are serializable have one. ``unit``, functions, exceptions, trait types and
opaque records do not, and neither does an inference variable. A phantom nominal argument
never reaches the wire, so it is canonicalized away first
(:meth:`~agnette.agl.semantics.type_table.TypeTable.canonical_schema_type`).

A bare type variable is a leaf that *oracle* answers for: it has a wire form exactly when
the oracle grants it ``Decodable``, and a dict key variable is ``Hashable`` exactly when the
oracle grants that. With no oracle a type variable has none, which is what a closed
position, such as an extern parameter type, needs.

:func:`wire_obstacle` is the same check reporting what it fails on.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, replace
from typing import assert_never

from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.semantics.type_table import (
    TypeTable,
    TypeVarSatisfies,
    no_type_var_satisfies,
    satisfies,
)
from agnette.agl.semantics.types import (
    ArrayType,
    BoolType,
    BottomType,
    DecimalType,
    DictType,
    EnumType,
    ExceptionType,
    FunctionType,
    InferenceVarType,
    IntType,
    JsonType,
    RecordType,
    TextType,
    TraitType,
    Type,
    TypeVarType,
    UnitType,
)

__all__ = ["WireObstacle", "wire_obstacle", "wire_serializable"]


class ObstacleKind(enum.Enum):
    """What keeps a type from having a wire form."""

    NO_WIRE_FORM = "no_wire_form"  # a leaf with none, or a type variable lacking ``Decodable``
    NOT_HASHABLE = "not_hashable"  # a dict key that is not ``Hashable``


@dataclass(frozen=True, slots=True)
class WireObstacle:
    """The first leaf of a type that has no wire form.

    ``leaf`` is the culprit type, or the dict key that is not ``Hashable``. ``through`` lists
    the record or enum member types whose fields reach it, innermost first, each with the field.
    """

    leaf: Type
    kind: ObstacleKind
    through: tuple[tuple[str, Type], ...] = ()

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
                text = f"'{self.leaf!r}' is not Hashable, so it cannot be a dict key"
            case ObstacleKind.NO_WIRE_FORM if isinstance(self.leaf, TypeVarType):
                text = (
                    f"type variable '{self.leaf!r}' may stand for a type with no JSON "
                    "representation"
                )
            case ObstacleKind.NO_WIRE_FORM:
                text = f"'{self.leaf!r}' has no JSON representation"
            case _ as unreachable:  # pragma: no cover
                assert_never(unreachable)
        if not self.through:
            return text
        path = ", ".join(f"field '{name}' of '{owner!r}'" for name, owner in self.through)
        return f"{text} (reached through {path})"

    def within(self, field_name: str, owner: Type) -> WireObstacle:
        """Return this obstacle reached through *field_name* of *owner*."""
        return replace(self, through=(*self.through, (field_name, owner)))


type _Memo = dict[tuple[Type, frozenset[Type]], WireObstacle | None]


def wire_serializable(
    typ: Type, table: TypeTable, oracle: TypeVarSatisfies = no_type_var_satisfies
) -> bool:
    """Return whether *typ* has a JSON wire form (see the module docstring)."""
    return wire_obstacle(typ, table, oracle) is None


def wire_obstacle(
    typ: Type, table: TypeTable, oracle: TypeVarSatisfies = no_type_var_satisfies
) -> WireObstacle | None:
    """Return what keeps *typ* from having a JSON wire form; ``None`` if it has one."""
    return _wire(typ, frozenset(), {}, table, oracle)


def _wire(
    typ: Type,
    seen: frozenset[Type],
    memo: _Memo,
    table: TypeTable,
    oracle: TypeVarSatisfies,
) -> WireObstacle | None:
    schema_type = table.canonical_schema_type(typ)
    memo_key = (schema_type, seen)
    if memo_key not in memo:
        memo[memo_key] = _wire_canonical(typ, schema_type, seen, memo, table, oracle)
    return memo[memo_key]


def _first_obstacle(
    fields: list[tuple[str, Type]],
    owner: Type,
    seen: frozenset[Type],
    memo: _Memo,
    table: TypeTable,
    oracle: TypeVarSatisfies,
) -> WireObstacle | None:
    """The first obstacle among the field types of *owner*."""
    for field_name, field_type in fields:
        obstacle = _wire(field_type, seen, memo, table, oracle)
        if obstacle is not None:
            return obstacle.within(field_name, owner)
    return None


def _wire_canonical(
    typ: Type,
    schema_type: Type,
    seen: frozenset[Type],
    memo: _Memo,
    table: TypeTable,
    oracle: TypeVarSatisfies,
) -> WireObstacle | None:
    """Answer for *schema_type*, the canonical form of *typ*; :func:`_wire` memoizes around this.

    An obstacle names *typ*, as written, rather than its canonical form.
    """
    if isinstance(schema_type, (TextType, JsonType, BoolType, IntType, DecimalType)):
        return None
    if isinstance(schema_type, TypeVarType):
        if oracle(schema_type.name, BuiltinTrait.DECODABLE):
            return None
        return WireObstacle(schema_type, ObstacleKind.NO_WIRE_FORM)
    if isinstance(schema_type, ArrayType):
        return _wire(schema_type.elem, seen, memo, table, oracle)
    if isinstance(schema_type, DictType):
        if not satisfies(schema_type.key, BuiltinTrait.HASHABLE, table, oracle):
            return WireObstacle(schema_type.key, ObstacleKind.NOT_HASHABLE)
        return _wire(schema_type.key, seen, memo, table, oracle) or _wire(
            schema_type.value, seen, memo, table, oracle
        )
    if isinstance(schema_type, RecordType):
        if schema_type.decl_id in table.opaque_declaration_ids():
            return WireObstacle(typ, ObstacleKind.NO_WIRE_FORM)
        if schema_type in seen:
            return None
        return _first_obstacle(
            list(table.record_fields(schema_type).items()),
            schema_type,
            seen | {schema_type},
            memo,
            table,
            oracle,
        )
    if isinstance(schema_type, EnumType):
        if schema_type in seen:
            return None
        return _first_obstacle(
            [
                (field_name, field_type)
                for member in table.enum_members(schema_type)
                for field_name, field_type in table.record_fields(member).items()
            ],
            schema_type,
            seen | {schema_type},
            memo,
            table,
            oracle,
        )
    if isinstance(
        schema_type,
        (ExceptionType, TraitType, UnitType, FunctionType, BottomType, InferenceVarType),
    ):
        return WireObstacle(typ, ObstacleKind.NO_WIRE_FORM)
    assert_never(schema_type)  # pragma: no cover
