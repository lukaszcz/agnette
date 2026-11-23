"""Unit tests for the ``Decodable`` predicate, wire forms and the evidence terms.

End-to-end behavior (parse, casts, forwarding) lives in the ``traits/`` and ``casts/``
programs; here the semantic layer is exercised directly on types and a checked module.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import assert_never

import pytest

from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.modules.ids import ENTRY_ID
from agnette.agl.semantics.evidence import (
    DecodableEv,
    GivenEv,
    InstanceEv,
    evidence_entries,
    evidence_term,
    given_entries,
    instance_decls,
    type_var_leaves,
)
from agnette.agl.semantics.traits import (
    NO_GIVENS,
    ConstraintSpec,
    Givens,
    Solved,
    decoding_obstacle,
    givens_of,
    solve_goal,
)
from agnette.agl.semantics.type_table import (
    BadDictKey,
    BadDictKeyField,
    BadKeyArgument,
    BuiltinGiven,
    DataProperty,
    JsonRepresentationCulprit,
    NonDataField,
    NonDataLeaf,
    TypeDef,
    TypeTable,
    create_seeded_type_table,
    no_builtin_given,
    satisfies,
)
from agnette.agl.semantics.types import (
    ArrayType,
    BoolType,
    BottomType,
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
)
from agnette.agl.semantics.wire import ObstacleKind, WireObstacle
from agnette.agl.typecheck.env import AglTypeError
from tests._agl_helpers import (
    check_agl_program,
    enum_type,
    next_decl_id,
    record_type,
    register_typedef,
)
from tests._obstacle_pins import DECODABLE_OBSTACLES, JSON_CHANGES, JSON_OBSTACLES

EvidenceKey = DecodableEv | GivenEv
T = TypeVarType("T")
U = TypeVarType("U")


def _table() -> TypeTable:
    """A table declaring the three builtin traits."""
    return create_seeded_type_table()


def _bound(table: TypeTable, *variables: TypeVarType) -> list[ConstraintSpec]:
    return [
        ConstraintSpec(table.builtin_trait(BuiltinTrait.DECODABLE, (variable,)))
        for variable in variables
    ]


def _holds_decodable(*names: str) -> BuiltinGiven:
    """An oracle under which exactly the named type variables are ``Decodable``."""
    return lambda typ, kind: (
        kind is BuiltinTrait.DECODABLE and isinstance(typ, TypeVarType) and typ.name in names
    )


def _wire_obstacle_of(
    table: TypeTable, typ: Type, oracle: BuiltinGiven = no_builtin_given
) -> WireObstacle | None:
    culprit = table.representation_culprit(typ, DataProperty.DECODABLE, oracle)
    return None if culprit is None else WireObstacle.of(culprit)


def _decodable_by_structure(
    typ: Type, table: TypeTable, oracle: BuiltinGiven = no_builtin_given
) -> bool:
    return satisfies(typ, BuiltinTrait.DECODABLE, table, oracle)


class TestDecodableSatisfaction:
    @pytest.mark.parametrize(
        "typ",
        [
            TextType(),
            JsonType(),
            BoolType(),
            IntType(),
            DecimalType(),
            ArrayType(IntType()),
            DictType(TextType(), ArrayType(IntType())),
        ],
    )
    def test_data_types_have_a_wire_form(self, typ: Type) -> None:
        assert _decodable_by_structure(typ, TypeTable())

    @pytest.mark.parametrize(
        "typ",
        [
            UnitType(),
            FunctionType(params=(IntType(),), result=IntType()),
            ArrayType(UnitType()),
            DictType(ArrayType(IntType()), IntType()),
        ],
    )
    def test_other_types_have_none(self, typ: Type) -> None:
        assert not _decodable_by_structure(typ, TypeTable())

    def test_a_type_variable_leaf_is_asked_of_the_oracle(self) -> None:
        table = TypeTable()
        assert not _decodable_by_structure(ArrayType(T), table)
        assert _decodable_by_structure(ArrayType(T), table, lambda typ, kind: True)
        asked: list[tuple[Type, BuiltinTrait]] = []

        def oracle(typ: Type, kind: BuiltinTrait) -> bool:
            asked.append((typ, kind))
            return True

        _decodable_by_structure(ArrayType(U), table, oracle)
        assert asked == [(U, BuiltinTrait.DECODABLE)]

    def test_exceptions_and_opaque_records_have_none(self) -> None:
        zoo = _zoo()
        for name in ("exception", "opaque", "holder", "shape"):
            assert not _decodable_by_structure(zoo.types[name], zoo.table)
        assert _decodable_by_structure(zoo.types["point"], zoo.table)

    def test_dict_keys_ask_the_oracle_for_hashable(self) -> None:
        table = TypeTable()
        keyed = DictType(T, IntType())
        assert not _decodable_by_structure(
            keyed, table, lambda typ, kind: kind is BuiltinTrait.DECODABLE
        )
        assert _decodable_by_structure(keyed, table, lambda typ, kind: True)


def _decodable(table: TypeTable, typ: Type, givens: Givens = NO_GIVENS) -> bool:
    goal = table.builtin_trait(BuiltinTrait.DECODABLE, (typ,))
    return isinstance(solve_goal(goal, table, givens), Solved)


@dataclass(frozen=True)
class _Zoo:
    """A table with the declarations the decodability table ranges over, by name."""

    table: TypeTable
    types: dict[str, Type]


def _zoo() -> _Zoo:
    table = _table()
    point, point_def = record_type("Point", {"x": IntType()})
    opaque, opaque_def = record_type("Opaque", {"id": IntType()})
    opaque_def = replace(opaque_def, opaque=True)
    boom_def = TypeDef(
        kind="exception", name="Boom", module_id=point.module_id, decl_node_id=next_decl_id()
    )
    boom = boom_def.handle()
    holder, holder_def = record_type("Holder", {"cause": boom})
    node_id = next_decl_id()
    self_reference = RecordType("Node", module_id=point.module_id, decl_id=node_id)
    node, node_def = record_type("Node", {"next": ArrayType(self_reference)}, decl_id=node_id)
    pair, pair_def = record_type("Pair", {"a": T, "b": U}, type_params=("T", "U"), type_args=(T, T))
    perfect_id = next_decl_id()
    grown = RecordType("Perfect", type_args=(pair,), module_id=point.module_id, decl_id=perfect_id)
    perfect, perfect_def = record_type(
        "Perfect",
        {"value": T, "next": grown},
        type_params=("T",),
        type_args=(IntType(),),
        decl_id=perfect_id,
    )
    box, box_def = record_type("Box", {"value": T}, type_params=("T",), type_args=(T,))
    phantom, phantom_def = record_type(
        "Phantom", {"n": IntType()}, type_params=("P",), type_args=(FunctionType((), IntType()),)
    )
    open_phantom = RecordType(
        "Phantom", type_args=(T,), module_id=point.module_id, decl_id=phantom_def.decl_node_id
    )
    keyed, keyed_def = record_type(
        "Keyed", {"table": DictType(T, IntType())}, type_params=("T",), type_args=(U,)
    )
    shape, shape_def = enum_type("Shape", {"Dot": {"at": point}, "Gone": {"by": boom}})
    option, option_def = enum_type(
        "Option", {"Some": {"value": T}, "Nothing": {}}, type_params=("T",), type_args=(T,)
    )
    wrap, wrap_def = record_type(
        "Wrap",
        {
            "w": RecordType(
                "Keyed", type_args=(T,), module_id=point.module_id, decl_id=keyed_def.decl_node_id
            )
        },
        type_params=("T",),
        type_args=(U,),
    )
    definitions = (
        point_def,
        opaque_def,
        boom_def,
        holder_def,
        node_def,
        pair_def,
        perfect_def,
        box_def,
        phantom_def,
        keyed_def,
        shape_def,
        option_def,
        wrap_def,
    )
    for definition in definitions:
        register_typedef(table, definition)
    types: dict[str, Type] = {
        "point": point,
        "opaque": opaque,
        "exception": boom,
        "holder": holder,
        "node": node,
        "perfect": perfect,
        "box": box,
        "phantom": phantom,
        "open_phantom": open_phantom,
        "keyed": keyed,
        "shape": shape,
        "option": option,
        "wrap": wrap,
    }
    return _Zoo(table, types)


class TestDecodableTable:
    """Decodability of the type zoo, as the ``Decodable`` goal solves it."""

    @pytest.mark.parametrize(
        "typ",
        [
            TextType(),
            IntType(),
            JsonType(),
            UnitType(),
            ArrayType(IntType()),
            DictType(TextType(), ArrayType(IntType())),
            DictType(IntType(), TextType()),
        ],
    )
    def test_closed_data_and_top_level_unit(self, typ: Type) -> None:
        assert _decodable(_table(), typ)

    @pytest.mark.parametrize(
        "typ",
        [
            ArrayType(UnitType()),
            DictType(TextType(), UnitType()),
            DictType(ArrayType(IntType()), IntType()),
            DictType(UnitType(), IntType()),
            FunctionType((), IntType()),
            T,
        ],
    )
    def test_nested_unit_functions_unhashable_keys_and_unbounded_variables_are_not(
        self, typ: Type
    ) -> None:
        assert not _decodable(_table(), typ)

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("point", True),
            ("opaque", False),
            ("exception", False),
            ("holder", False),
            ("node", True),
            ("perfect", False),
            ("shape", False),
        ],
    )
    def test_nominals(self, name: str, expected: bool) -> None:
        zoo = _zoo()
        assert _decodable(zoo.table, zoo.types[name]) is expected
        assert _decodable(zoo.table, ArrayType(zoo.types[name])) is expected

    def test_variables_need_givens(self) -> None:
        zoo = _zoo()
        table = zoo.table
        bound = givens_of(_bound(table, T), table)
        keyed = givens_of(
            [*_bound(table, U), ConstraintSpec(table.builtin_trait(BuiltinTrait.HASHABLE, (U,)))],
            table,
        )
        assert not _decodable(zoo.table, zoo.types["box"])
        assert _decodable(zoo.table, zoo.types["box"], bound)
        assert not _decodable(zoo.table, ArrayType(zoo.types["box"]))
        assert not _decodable(zoo.table, zoo.types["keyed"], bound)
        assert _decodable(zoo.table, zoo.types["keyed"], keyed)
        assert not _decodable(zoo.table, DictType(T, IntType()), bound)
        for typ in (T, ArrayType(T), DictType(TextType(), ArrayType(T))):
            assert _decodable(zoo.table, typ, bound)
        assert not _decodable(zoo.table, ArrayType(U), bound)
        assert not _decodable(zoo.table, DictType(T, U), bound)

    def test_phantom_arguments_are_erased_but_their_variables_still_need_givens(self) -> None:
        zoo = _zoo()
        assert _decodable(zoo.table, zoo.types["phantom"])
        assert not _decodable(zoo.table, zoo.types["open_phantom"])
        assert _decodable(
            zoo.table, zoo.types["open_phantom"], givens_of(_bound(zoo.table, T), zoo.table)
        )


_FN = FunctionType((), IntType())


def _matrix(zoo: _Zoo) -> dict[str, tuple[str, Type]]:
    """The type zoo and a few more leaves under each wrapper, as ``key -> (givens, type)``.

    A key reads ``givens/wrapper/leaf``; ``dec_t`` holds ``Decodable[T]``. Wrappers put a leaf
    in a dict key, a generic record, a record whose field is another generic, and a generic
    in a generic, which reaches it through fields and type arguments.
    """
    table = zoo.table

    def generic(name: str, argument: Type) -> Type:
        return table.typedef_of(zoo.types[name].decl_id).handle((argument,))

    # A type with no finite schema is rejected before its wire form is explained.
    leaves: dict[str, Type] = {
        **{name: typ for name, typ in zoo.types.items() if name != "perfect"},
        "unit": UnitType(),
        "fn": _FN,
        "t": T,
        "u": U,
        "ints": ArrayType(IntType()),
    }
    wrappers: dict[str, Callable[[Type], Type]] = {
        "id": lambda leaf: leaf,
        "dict_key": lambda leaf: DictType(leaf, IntType()),
        "box": lambda leaf: generic("box", leaf),
        "wrap": lambda leaf: generic("wrap", leaf),
        "box_box": lambda leaf: generic("box", generic("box", leaf)),
    }
    return {
        f"{givens}/{wrapper}/{leaf_name}": (givens, wrap(leaf))
        for givens in ("none", "dec_t")
        for wrapper, wrap in wrappers.items()
        for leaf_name, leaf in leaves.items()
    }


def _summary(obstacle: WireObstacle | None) -> tuple[str, str, tuple[str, ...]] | None:
    """The leaf, kind and ``field@owner`` path of *obstacle*."""
    if obstacle is None:
        return None
    path = tuple(f"{field}@{owner!r}" for field, owner in obstacle.through)
    return (repr(obstacle.leaf), obstacle.kind.value, path)


def _json_summary(culprit: JsonRepresentationCulprit | None) -> tuple[str, ...] | None:
    """The culprit's class and what it names: declaration fields as ``Owner.field``."""
    match culprit:
        case None:
            return None
        case NonDataLeaf(leaf=leaf):
            return ("leaf", repr(leaf))
        case NonDataField(typedef=typedef, field_name=name, field_type=field_type):
            return ("field", f"{typedef.name}.{name}", repr(field_type))
        case BadDictKey(key_type=key):
            return ("key", repr(key))
        case BadDictKeyField(typedef=typedef, field_name=name, key_type=key):
            return ("key_field", f"{typedef.name}.{name}", repr(key))
        case BadKeyArgument(source=source, field_name=name, target=target, param_name=param):
            where = "-" if source is None else f"{source.name}.{name}"
            return ("key_argument", where, f"{target.name}.{param}", repr(culprit.argument))
        case _ as unreachable:
            assert_never(unreachable)


class TestDecodingObstacle:
    """The failure explanation agrees with the goal: no obstacle exactly when it holds."""

    @pytest.mark.parametrize(
        "name",
        [
            "point",
            "opaque",
            "exception",
            "holder",
            "node",
            "perfect",
            "shape",
            "box",
            "open_phantom",
        ],
    )
    def test_an_obstacle_exists_exactly_when_the_goal_fails(self, name: str) -> None:
        zoo = _zoo()
        typ = zoo.types[name]
        assert (decoding_obstacle(typ, zoo.table, NO_GIVENS) is None) is _decodable(zoo.table, typ)

    def test_unit_has_none(self) -> None:
        assert decoding_obstacle(UnitType(), _table(), NO_GIVENS) is None

    def test_hashable_given_does_not_supply_decodable_evidence(self) -> None:
        zoo = _zoo()
        key = zoo.types["box"]
        typ = DictType(key, IntType())
        given = givens_of(
            [ConstraintSpec(zoo.table.builtin_trait(BuiltinTrait.HASHABLE, (key,)))], zoo.table
        )
        assert not _decodable(zoo.table, typ, given)
        obstacle = decoding_obstacle(typ, zoo.table, given)
        assert obstacle is not None
        assert obstacle.missing == ((BuiltinTrait.DECODABLE, "T"),)

    def test_a_phantom_variable_without_a_given_is_named(self) -> None:
        zoo = _zoo()
        obstacle = decoding_obstacle(zoo.types["open_phantom"], zoo.table, NO_GIVENS)
        assert obstacle is not None
        assert obstacle.missing == ((BuiltinTrait.DECODABLE, "T"),)


class TestWireObstacle:
    """The culprit search under the ``Decodable`` policy names the failing leaf and its kind."""

    @staticmethod
    def _obstacle(
        table: TypeTable, typ: Type, oracle: BuiltinGiven = no_builtin_given
    ) -> WireObstacle:
        obstacle = _wire_obstacle_of(table, typ, oracle)
        assert obstacle is not None
        return obstacle

    @pytest.mark.parametrize(
        ("typ", "leaf"),
        [
            (ArrayType(UnitType()), UnitType()),
            (DictType(TextType(), FunctionType((), IntType())), FunctionType((), IntType())),
        ],
    )
    def test_structural_leaf(self, typ: Type, leaf: Type) -> None:
        obstacle = self._obstacle(_table(), typ)
        assert (obstacle.leaf, obstacle.kind, obstacle.through) == (
            leaf,
            ObstacleKind.NO_WIRE_FORM,
            (),
        )

    @pytest.mark.parametrize("name", ["exception", "opaque"])
    def test_exceptions_and_opaque_records_are_leaves(self, name: str) -> None:
        zoo = _zoo()
        for typ in (zoo.types[name], ArrayType(zoo.types[name])):
            obstacle = self._obstacle(zoo.table, typ)
            assert obstacle.leaf == zoo.types[name]
            assert obstacle.kind is ObstacleKind.NO_WIRE_FORM

    def test_a_field_carries_the_leaf(self) -> None:
        zoo = _zoo()
        obstacle = self._obstacle(zoo.table, zoo.types["holder"])
        assert obstacle.leaf == zoo.types["exception"]
        assert obstacle.through == (("cause", zoo.types["holder"]),)

    def test_enum_member_field(self) -> None:
        zoo = _zoo()
        obstacle = self._obstacle(zoo.table, zoo.types["shape"])
        assert obstacle.kind is ObstacleKind.NO_WIRE_FORM
        assert obstacle.through == (("by", zoo.types["shape"]),)

    def test_a_nominal_argument_leaf(self) -> None:
        zoo = _zoo()
        unit_box = RecordType(
            "Box", type_args=(UnitType(),), module_id=ENTRY_ID, decl_id=zoo.types["box"].decl_id
        )
        assert self._obstacle(zoo.table, unit_box).leaf == UnitType()

    def test_unhashable_dict_key(self) -> None:
        obstacle = self._obstacle(_table(), DictType(ArrayType(IntType()), IntType()))
        assert obstacle.kind is ObstacleKind.NOT_HASHABLE
        assert obstacle.leaf == ArrayType(IntType())

    def test_unbounded_variables_name_the_missing_trait(self) -> None:
        zoo = _zoo()
        table = zoo.table
        bound = _holds_decodable("T")
        plain = self._obstacle(table, ArrayType(T))
        assert (plain.leaf, plain.kind) == (T, ObstacleKind.NO_WIRE_FORM)
        assert plain.missing_trait is BuiltinTrait.DECODABLE
        key = self._obstacle(table, DictType(T, IntType()), bound)
        assert (key.leaf, key.kind) == (T, ObstacleKind.NOT_HASHABLE)
        assert key.missing_trait is BuiltinTrait.HASHABLE
        keyed = self._obstacle(table, zoo.types["keyed"], bound)
        assert keyed.kind is ObstacleKind.NOT_HASHABLE

    def test_a_declaration_field_with_an_unhashable_key(self) -> None:
        table = _table()
        keyed, keyed_def = record_type("Table", {"rows": DictType(ArrayType(IntType()), IntType())})
        register_typedef(table, keyed_def)
        obstacle = self._obstacle(table, keyed)
        assert (obstacle.leaf, obstacle.kind) == (ArrayType(IntType()), ObstacleKind.NOT_HASHABLE)
        assert obstacle.through == (("rows", keyed),)

    def test_a_phantom_variable_is_named(self) -> None:
        zoo = _zoo()
        obstacle = self._obstacle(zoo.table, zoo.types["open_phantom"])
        assert obstacle.leaf == T

    def test_the_search_is_parameterized_by_policy(self) -> None:
        zoo = _zoo()
        boom = zoo.types["exception"]
        decodable = DataProperty.DECODABLE
        assert zoo.table.representation_culprit(boom) is None
        assert zoo.table.representation_culprit(boom, decodable) == NonDataLeaf(boom)
        assert zoo.table.representation_culprit(ArrayType(BottomType()), decodable) == NonDataLeaf(
            BottomType()
        )
        assert zoo.table.representation_culprit(ArrayType(BottomType())) is None
        assert zoo.table.representation_culprit(DictType(T, IntType()), decodable) == BadDictKey(T)
        assert zoo.table.representation_culprit(ArrayType(T), decodable) == NonDataLeaf(T)


class TestObstaclesOverTheTypeMatrix:
    """Each explanation names the leaf, the kind and the full path of instantiated owners."""

    def test_decodable(self) -> None:
        zoo = _zoo()
        oracles = {"none": no_builtin_given, "dec_t": _holds_decodable("T")}
        actual = {
            key: _summary(_wire_obstacle_of(zoo.table, typ, oracles[givens]))
            for key, (givens, typ) in _matrix(zoo).items()
        }
        assert {key: text for key, text in actual.items() if text is not None} == (
            DECODABLE_OBSTACLES
        )

    def test_json(self) -> None:
        zoo = _zoo()
        actual = {
            key: _json_summary(zoo.table.representation_culprit(typ))
            for key, (givens, typ) in _matrix(zoo).items()
            if givens == "none"
        }
        assert {key: text for key, text in actual.items() if text is not None} == {
            **JSON_OBSTACLES,
            **JSON_CHANGES,
        }

    def test_json_changes_are_new_clauses_key_first_or_type_variables(self) -> None:
        for key, changed in JSON_CHANGES.items():
            before = JSON_OBSTACLES.get(key)
            assert before is None or before[0] == "leaf", key
            if before is not None:
                assert changed[0] in {"key", "field"}, key


class TestCulpritOrder:
    """One order serves every property: a dict key that is not ``Hashable`` is named at its
    dict, and a shallower declaration is named before a deeper one."""

    @staticmethod
    def _summary_of(table: TypeTable, typ: Type) -> tuple[str, str, tuple[str, ...]] | None:
        return _summary(_wire_obstacle_of(table, typ))

    @pytest.mark.parametrize(
        "key", [UnitType(), FunctionType((), IntType()), ArrayType(UnitType())]
    )
    def test_a_bad_key_is_named_before_anything_inside_it(self, key: Type) -> None:
        summary = self._summary_of(_table(), DictType(key, IntType()))
        assert summary == (repr(key), "not_hashable", ())

    def test_the_key_of_a_record_is_named_before_the_variable_inside_it(self) -> None:
        zoo = _zoo()
        table = zoo.table
        keyed = table.typedef_of(zoo.types["keyed"].decl_id).handle((U,))
        given = givens_of(_bound(table, U), table)
        obstacle = _wire_obstacle_of(table, DictType(keyed, IntType()), _holds_decodable("U"))
        assert obstacle is not None
        assert (obstacle.leaf, obstacle.kind, obstacle.missing_trait) == (
            keyed,
            ObstacleKind.NOT_HASHABLE,
            None,
        )
        explained = decoding_obstacle(DictType(keyed, IntType()), table, given)
        assert explained is not None
        assert explained.missing == ()

    def test_a_shallower_declaration_is_named_before_a_deeper_one(self) -> None:
        table = _table()
        inner, inner_def = record_type("Inner", {"f": FunctionType((), IntType())})
        outer, outer_def = record_type(
            "Outer", {"a": inner, "b": DictType(ArrayType(IntType()), IntType())}
        )
        for definition in (inner_def, outer_def):
            register_typedef(table, definition)
        assert self._summary_of(table, outer) == ("array[int]", "not_hashable", ("b@Outer",))


class TestEvidenceTerms:
    def test_only_non_erased_entries_take_evidence(self) -> None:
        table = _table()
        constraints = [
            ConstraintSpec(table.builtin_trait(BuiltinTrait.HASHABLE, (T,))),
            ConstraintSpec(table.builtin_trait(BuiltinTrait.DECODABLE, (T,))),
            ConstraintSpec(table.builtin_trait(BuiltinTrait.EQ, (U,))),
            ConstraintSpec(table.builtin_trait(BuiltinTrait.DECODABLE, (U,))),
        ]
        assert evidence_entries(constraints, table) == (1, 3)

    def test_variable_leaves_are_listed_in_name_order(self) -> None:
        assert type_var_leaves(DictType(U, ArrayType(T))) == ("T", "U")
        assert type_var_leaves(IntType()) == ()

    def test_a_structural_goal_has_no_evidence(self) -> None:
        table = _table()
        goal = table.builtin_trait(BuiltinTrait.EQ, (IntType(),))
        solved = solve_goal(goal, table, NO_GIVENS)
        assert isinstance(solved, Solved)
        assert evidence_term(goal, solved, table, NO_GIVENS) is None

    def test_a_given_is_its_own_evidence(self) -> None:
        table = _table()
        givens = givens_of(_bound(table, U, T), table)
        goal = table.builtin_trait(BuiltinTrait.DECODABLE, (T,))
        solved = solve_goal(goal, table, givens)
        assert isinstance(solved, Solved)
        assert evidence_term(goal, solved, table, givens) == GivenEv(1)

    def test_a_closed_type_is_a_descriptor_without_arguments(self) -> None:
        table = _table()
        goal = table.builtin_trait(BuiltinTrait.DECODABLE, (ArrayType(IntType()),))
        solved = solve_goal(goal, table, NO_GIVENS)
        assert isinstance(solved, Solved)
        assert evidence_term(goal, solved, table, NO_GIVENS) == DecodableEv(
            ArrayType(IntType()), ()
        )

    def test_a_composed_type_takes_the_givens_of_its_leaves(self) -> None:
        table = _table()
        givens = givens_of(_bound(table, U, T), table)
        typ = DictType(TextType(), ArrayType(T))
        goal = table.builtin_trait(BuiltinTrait.DECODABLE, (typ,))
        solved = solve_goal(goal, table, givens)
        assert isinstance(solved, Solved)
        assert evidence_term(goal, solved, table, givens) == DecodableEv(typ, (GivenEv(1),))

    def test_two_leaves_are_supplied_in_name_order(self) -> None:
        table = _table()
        givens = givens_of(
            [
                *_bound(table, U, T),
                ConstraintSpec(table.builtin_trait(BuiltinTrait.HASHABLE, (U,))),
            ],
            table,
        )
        typ = DictType(U, ArrayType(T))
        goal = table.builtin_trait(BuiltinTrait.DECODABLE, (typ,))
        solved = solve_goal(goal, table, givens)
        assert isinstance(solved, Solved)
        assert evidence_term(goal, solved, table, givens) == DecodableEv(
            typ, (GivenEv(1), GivenEv(0))
        )


_PROGRAM = """\
def decode[T]{Decodable[T]}(source: text) -> T = parse(source)

def decode-array[T]{Hashable[T], Decodable[T]}(source: text) -> array[T] = decode(source)

def use-int() -> int = decode::[int]::{_}("1")

def use-nested[A]{Decodable[A]}(source: text) -> array[array[A]] = decode(source)
"""


def test_decodable_rejects_explicit_evidence_expression(tmp_path: Path) -> None:
    source = """\
def parse-it[T]{Decodable[T]}(source: text) -> T = parse(source)

def use() -> int = parse-it::[int]::{raise Abort(message = "wrong")}("4")
"""
    with pytest.raises(AglTypeError):
        check_agl_program(tmp_path, {"entry": source})


class TestCheckedEvidence:
    @pytest.fixture
    def evidence(self, tmp_path: Path) -> list[tuple[EvidenceKey, ...]]:
        checked = check_agl_program(tmp_path, {"entry": _PROGRAM})
        module = checked.modules[ENTRY_ID]
        return [tuple(terms) for terms in module.evidence.values()]

    def test_every_constrained_occurrence_records_one_term_per_evidence_entry(
        self, evidence: list[tuple[EvidenceKey, ...]]
    ) -> None:
        assert all(len(terms) == 1 for terms in evidence)
        assert len(evidence) == 4

    def test_closed_occurrences_record_closed_descriptors(
        self, evidence: list[tuple[EvidenceKey, ...]]
    ) -> None:
        assert (DecodableEv(IntType(), ()),) in evidence

    def test_generic_occurrences_forward_the_enclosing_given(
        self, evidence: list[tuple[EvidenceKey, ...]]
    ) -> None:
        assert (GivenEv(0),) in evidence
        # A given is named by its constraint-block entry, erased entries included.
        assert any(
            isinstance(terms[0], DecodableEv) and terms[0].args == (GivenEv(1),)
            for terms in evidence
        )


def test_given_entries_look_inside_instance_and_decodable_terms() -> None:
    term = InstanceEv(
        1, (GivenEv(entry=0), InstanceEv(2, (DecodableEv(JsonType(), (GivenEv(3),)),)))
    )

    assert sorted(given_entries((term,))) == [0, 3]


def test_deep_shared_instance_evidence_walks_outermost_first() -> None:
    depth = 1200
    term = InstanceEv(0)
    for decl in range(1, depth):
        term = InstanceEv(decl, (term,))

    assert list(instance_decls((term, term))) == list(reversed(range(depth)))
