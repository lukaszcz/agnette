"""Unit tests for the ``Decodable`` predicate, wire forms and the evidence terms.

End-to-end behavior (parse, casts, forwarding) lives in the ``traits/`` and ``casts/``
programs; here the semantic layer is exercised directly on types and a checked module.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from unittest import mock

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
from agnette.agl.semantics.type_table import TypeDef, TypeTable, create_seeded_type_table
from agnette.agl.semantics.types import (
    ArrayType,
    BoolType,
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
from agnette.agl.semantics.wire import wire_serializable
from tests._agl_helpers import (
    check_agl_program,
    enum_type,
    next_decl_id,
    record_type,
    register_typedef,
)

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


class TestWireSerializable:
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
        assert wire_serializable(typ, TypeTable())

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
        assert not wire_serializable(typ, TypeTable())

    def test_a_type_variable_leaf_is_asked_of_the_oracle(self) -> None:
        table = TypeTable()
        assert not wire_serializable(ArrayType(T), table)
        assert wire_serializable(ArrayType(T), table, lambda name, kind: True)
        asked: list[tuple[str, BuiltinTrait]] = []

        def oracle(name: str, kind: BuiltinTrait) -> bool:
            asked.append((name, kind))
            return True

        wire_serializable(DictType(TextType(), ArrayType(U)), table, oracle)
        assert asked == [("U", BuiltinTrait.DECODABLE)]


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


class TestDecodingObstacleIsLazy:
    @pytest.mark.parametrize(("name", "solved"), [("point", True), ("opaque", False)])
    def test_solving_never_builds_the_obstacle(self, name: str, solved: bool) -> None:
        zoo = _zoo()
        goal = zoo.table.builtin_trait(BuiltinTrait.DECODABLE, (zoo.types[name],))
        with mock.patch("agnette.agl.semantics.traits.decoding_obstacle") as obstacle:
            result = solve_goal(goal, zoo.table, NO_GIVENS)
        assert isinstance(result, Solved) is solved
        obstacle.assert_not_called()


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

    def test_a_phantom_variable_without_a_given_is_named(self) -> None:
        zoo = _zoo()
        obstacle = decoding_obstacle(zoo.types["open_phantom"], zoo.table, NO_GIVENS)
        assert obstacle is not None
        assert obstacle.missing == ((BuiltinTrait.DECODABLE, "T"),)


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

def use-int() -> int = decode::[int]("1")

def use-nested[A]{Decodable[A]}(source: text) -> array[array[A]] = decode(source)
"""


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
