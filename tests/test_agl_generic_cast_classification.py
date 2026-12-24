"""The classification of casts between open types agrees with their instantiations."""

from __future__ import annotations

from functools import cache
from itertools import product

from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.modules.ids import ENTRY_ID
from agnette.agl.semantics.type_table import (
    TypeDef,
    TypeTable,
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
    RecordType,
    TextType,
    Type,
    TypeVarType,
    UnitType,
    free_type_vars,
    substitute,
)
from agnette.agl.zones import ParamZone


def nominal_pairs(table: TypeTable) -> tuple[list[Type], list[Type]]:
    """Declare two enums sharing a member, a two-parameter record and two exceptions.

    Returns their open types and closed ones.
    """
    shared = TypeDef(kind="record", name="Shared", module_id=ENTRY_ID, decl_node_id=800001)
    phantom = TypeDef(
        kind="record",
        name="Ph",
        module_id=ENTRY_ID,
        type_params=("T", "U"),
        fields=(("value", TypeVarType("T")),),
        field_kinds=(ParamZone.STANDARD,),
        decl_node_id=800002,
    )
    enums = [
        TypeDef(
            kind="enum",
            name=name,
            module_id=ENTRY_ID,
            type_params=("T",),
            members=(
                shared.record_handle(),
                RecordType(own, (TypeVarType("T"),), scope_path=(name,), decl_id=member_id),
            ),
            decl_node_id=decl_id,
        )
        for name, own, decl_id, member_id in (
            ("Left", "left", 800003, 800004),
            ("Right", "right", 800005, 800006),
        )
    ]
    for member in (
        TypeDef(
            kind="record",
            name=own,
            scope_path=(enum.name,),
            module_id=ENTRY_ID,
            type_params=("T",),
            fields=(("value", TypeVarType("T")),),
            field_kinds=(ParamZone.STANDARD,),
            decl_node_id=member_id,
        )
        for enum, own, member_id in zip(enums, ("left", "right"), (800004, 800006), strict=True)
    ):
        table.register(member)
    base = TypeDef(kind="exception", name="Base", module_id=ENTRY_ID, decl_node_id=800007)
    derived = TypeDef(
        kind="exception", name="Derived", module_id=ENTRY_ID, base=800007, decl_node_id=800008
    )
    for typedef in (shared, phantom, *enums, base, derived):
        table.register(typedef)

    t, u = TypeVarType("T"), TypeVarType("U")
    exceptions: list[Type] = [base.exception_handle(), derived.exception_handle()]
    opened: list[Type] = [
        phantom.record_handle((t, u)),
        phantom.record_handle((u, t)),
        *(enum.enum_handle((var,)) for enum in enums for var in (t, u)),
        *(ArrayType(e) for e in exceptions),
    ]
    closed: list[Type] = [
        shared.record_handle(),
        phantom.record_handle((IntType(), TextType())),
        *(enum.enum_handle((IntType(),)) for enum in enums),
        *exceptions,
    ]
    return opened, closed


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
    opened, closed_nominals = nominal_pairs(table)
    types += [*opened, *closed_nominals]
    closed = [
        *atoms,
        *wrapped([IntType(), TextType()]),
        ArrayType(ArrayType(IntType())),
        *closed_nominals,
    ]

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
