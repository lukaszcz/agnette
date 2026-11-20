"""Unit tests for the ``Decodable`` predicate, wire forms and the evidence terms.

End-to-end behavior (parse, casts, forwarding) lives in the ``traits/`` and ``casts/``
programs; here the semantic layer is exercised directly on types and a checked module.
"""

from __future__ import annotations

from pathlib import Path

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
    Solved,
    decodable,
    givens_of,
    solve_goal,
)
from agnette.agl.semantics.type_table import TraitDef, TypeTable
from agnette.agl.semantics.types import (
    ArrayType,
    BoolType,
    DecimalType,
    DictType,
    FunctionType,
    IntType,
    JsonType,
    TextType,
    Type,
    TypeVarType,
    UnitType,
)
from agnette.agl.semantics.wire import wire_serializable
from tests._agl_helpers import check_agl_program

EvidenceKey = DecodableEv | GivenEv
T = TypeVarType("T")
U = TypeVarType("U")


def _table() -> TypeTable:
    """A table declaring the three builtin traits."""
    table = TypeTable()
    for index, (name, kind) in enumerate(
        (
            ("Eq", BuiltinTrait.EQ),
            ("Hashable", BuiltinTrait.HASHABLE),
            ("Decodable", BuiltinTrait.DECODABLE),
        )
    ):
        table.register_trait(
            TraitDef(
                name=name,
                module_id=ENTRY_ID,
                scope_path=(),
                decl_node_id=9000 + index,
                type_params=("A",),
                supertraits=(),
                builtin=kind,
            )
        )
    return table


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


class TestDecodablePredicate:
    def test_unit_is_decodable(self) -> None:
        table = _table()
        assert decodable(UnitType(), table, NO_GIVENS)

    def test_a_closed_data_type_is_decodable(self) -> None:
        table = _table()
        assert decodable(DictType(TextType(), ArrayType(IntType())), table, NO_GIVENS)

    @pytest.mark.parametrize(
        "typ",
        [
            FunctionType(params=(), result=IntType()),
            ArrayType(UnitType()),
            T,
        ],
    )
    def test_functions_exceptions_wireless_composites_and_unbounded_variables_are_not(
        self, typ: Type
    ) -> None:
        assert not decodable(typ, _table(), NO_GIVENS)

    def test_a_bounded_variable_and_types_built_from_it_are_decodable(self) -> None:
        table = _table()
        givens = givens_of(_bound(table, T), table)
        for typ in (T, ArrayType(T), DictType(TextType(), ArrayType(T))):
            assert decodable(typ, table, givens)

    def test_every_variable_of_a_type_must_be_bounded(self) -> None:
        table = _table()
        givens = givens_of(_bound(table, T), table)
        assert not decodable(ArrayType(U), table, givens)
        assert not decodable(DictType(T, U), table, givens)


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
