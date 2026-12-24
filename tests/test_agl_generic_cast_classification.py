"""The classification of casts between open types agrees with their instantiations."""

from __future__ import annotations

from functools import cache
from itertools import product

from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.semantics.type_table import (
    as_cast_classification,
    cast_classification,
    create_seeded_type_table,
)
from agnette.agl.semantics.types import (
    ArrayType,
    CastKind,
    DecimalType,
    DictType,
    FunctionType,
    IntType,
    JsonType,
    TextType,
    Type,
    TypeVarType,
    UnitType,
    free_type_vars,
    substitute,
)


def test_open_casts_are_valid_iff_some_instantiation_is() -> None:
    table = create_seeded_type_table()

    def some(typ: Type) -> Type:
        return next(m for m in table.enum_members(table.option_handle(typ)) if m.name == "Some")

    def wrapped(types: list[Type]) -> list[Type]:
        return [make(t) for make in (ArrayType, table.option_handle, some) for t in types]

    function = FunctionType(params=(IntType(),), result=IntType())
    trait = table.builtin_trait(BuiltinTrait.SHOW, (IntType(),))
    atoms: list[Type] = [
        TextType(),
        JsonType(),
        IntType(),
        DecimalType(),
        UnitType(),
        function,
    ]
    variables: list[Type] = [TypeVarType("T"), TypeVarType("U")]
    types = [
        *atoms,
        trait,
        *variables,
        *wrapped([*variables, IntType(), UnitType(), function]),
        ArrayType(ArrayType(TypeVarType("T"))),
        DictType(TextType(), TypeVarType("T")),
    ]
    closed = [*atoms, *wrapped([IntType(), TextType()]), ArrayType(ArrayType(IntType()))]

    @cache
    def valid(source: Type, target: Type) -> bool:
        return cast_classification(source, target, table) != CastKind.STATIC_ERROR

    def witnessed(source: Type, target: Type) -> bool:
        names = sorted(free_type_vars(source) | free_type_vars(target))
        for args in product(closed, repeat=len(names)):
            subst = dict(zip(names, args, strict=True))
            concrete = substitute(target, subst)
            # ``()`` cast to a parameter is itself where that stands for ``unit`` or ``text``.
            if isinstance(source, UnitType) and isinstance(target, TypeVarType):
                if concrete in (UnitType(), TextType()):
                    return True
            if valid(substitute(source, subst), concrete):
                return True
        return False

    disagreements = [
        (source, target)
        for source, target in product(types, repeat=2)
        if free_type_vars(source) | free_type_vars(target)
        and (as_cast_classification(source, target, table) != CastKind.STATIC_ERROR)
        != witnessed(source, target)
    ]
    assert disagreements == []
