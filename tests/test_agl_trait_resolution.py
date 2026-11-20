"""Unit tests for trait givens, supertrait closure, goal resolution and trait shells.

Traits are declared straight into a ``TypeTable``; the end-to-end behavior of
supertraits lives in the ``traits/`` programs and the ``type/trait_*`` rejections.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.modules.ids import ENTRY_ID
from agnette.agl.scope.program import resolve_program
from agnette.agl.semantics.traits import (
    NO_GIVENS,
    ConstraintSpec,
    GoalFailure,
    Solved,
    Unsolved,
    entailed_entries,
    fixing_type_vars,
    givens_of,
    goal_may_hold,
    solve_goal,
    supertrait_cycle,
)
from agnette.agl.semantics.type_table import (
    TraitDef,
    TypeTable,
    cast_classification,
    is_json_convertible,
    no_type_var_satisfies,
    satisfies,
)
from agnette.agl.semantics.types import (
    ArrayType,
    FunctionType,
    InferenceVarType,
    IntType,
    TextType,
    TraitType,
    TypeVarType,
    replace_type_children,
    type_children,
)
from agnette.agl.typecheck.program import check_program
from tests.agl.ir_harness import make_graph_from_files

T = TypeVarType("T")
_NEXT_ID = iter(range(5000, 6000))


def _declare(
    table: TypeTable,
    name: str,
    *supertraits: tuple[str, ...],
    builtin: BuiltinTrait | None = None,
) -> TraitDef:
    """Register ``trait name[A] extends s[A]...`` (each supertrait named by its name)."""
    definition = TraitDef(
        name=name,
        module_id=ENTRY_ID,
        scope_path=(),
        decl_node_id=next(_NEXT_ID),
        type_params=("A",),
        supertraits=tuple(
            _by_name(table, parent).handle((TypeVarType("A"),)) for (parent,) in supertraits
        ),
        builtin=builtin,
    )
    table.register_trait(definition)
    return definition


def _failure(result: Solved | Unsolved) -> GoalFailure:
    """Return why *result* is no solution."""
    assert isinstance(result, Unsolved)
    return result.failure


def _by_name(table: TypeTable, name: str) -> TraitDef:
    found = table.trait_named((ENTRY_ID, (), name))
    assert found is not None
    return found


def _spec(table: TypeTable, name: str, argument: TypeVarType = T) -> ConstraintSpec:
    return ConstraintSpec(_by_name(table, name).handle((argument,)))


@pytest.fixture
def table() -> TypeTable:
    """``Base``; ``Left``/``Right`` extend it; ``Top`` extends both; ``Chain`` extends ``Left``."""
    table = TypeTable()
    _declare(table, "Base")
    _declare(table, "Left", ("Base",))
    _declare(table, "Right", ("Base",))
    _declare(table, "Top", ("Left",), ("Right",))
    _declare(table, "Chain", ("Left",))
    return table


class TestTraitRegistry:
    def test_a_trait_is_found_by_declaration_key_and_by_identity(self, table: TypeTable) -> None:
        base = _by_name(table, "Base")
        assert table.traits_by_id()[base.decl_node_id] is base
        assert base in table.traits()
        assert table.trait_named((ENTRY_ID, (), "Missing")) is None

    def test_a_fork_keeps_traits_and_merges_back(self, table: TypeTable) -> None:
        fork = table.fork()
        extra = _declare(fork, "Extra")
        assert table.trait_named(extra.declaration_key) is None
        table.merge_from(fork)
        assert table.trait_named(extra.declaration_key) == extra
        assert _by_name(fork, "Base") == _by_name(table, "Base")


class TestGivens:
    def test_an_entry_is_given_with_every_supertrait_and_its_path(self, table: TypeTable) -> None:
        givens = givens_of([_spec(table, "Top")], table)

        reached = [
            (given.trait.name, given.entry, [(step.trait, step.position) for step in given.path])
            for given in givens.entries
        ]
        top, left, right = (_by_name(table, name).decl_node_id for name in ("Top", "Left", "Right"))

        assert reached == [
            ("Top", 0, []),
            ("Left", 0, [(top, 0)]),
            ("Base", 0, [(top, 0), (left, 0)]),
            ("Right", 0, [(top, 1)]),
            ("Base", 0, [(top, 1), (right, 0)]),
        ]

    def test_supertraits_apply_the_entry_arguments(self) -> None:
        table = TypeTable()
        _declare(table, "Base")
        _declare(table, "Mid", ("Base",))

        (_, base) = givens_of([_spec(table, "Mid", TypeVarType("K"))], table).entries

        assert base.trait.type_args == (TypeVarType("K"),)

    def test_a_builtin_trait_resolves_to_its_declaration_once_declared(self) -> None:
        table = TypeTable()
        fallback = table.builtin_trait(BuiltinTrait.EQ, (T,))
        declared = _declare(table, "Eq", builtin=BuiltinTrait.EQ)

        assert table.builtin_trait(BuiltinTrait.EQ, (T,)) == declared.handle((T,))
        assert table.builtin_trait_kind(declared.handle((T,))) is BuiltinTrait.EQ
        assert table.builtin_trait_kind(fallback) is BuiltinTrait.EQ
        assert fallback.decl_id != declared.decl_node_id


class TestEntailment:
    def test_an_entry_a_later_supertrait_provides_is_entailed(self, table: TypeTable) -> None:
        constraints = [_spec(table, "Base"), _spec(table, "Chain")]

        assert entailed_entries(constraints, table) == ((0, 1),)

    def test_unrelated_or_differently_applied_entries_entail_nothing(
        self, table: TypeTable
    ) -> None:
        constraints = [_spec(table, "Base", TypeVarType("U")), _spec(table, "Chain")]

        assert entailed_entries(constraints, table) == ()


class TestGoalResolution:
    def test_a_given_solves_its_own_goal_and_its_supertraits(self, table: TypeTable) -> None:
        givens = givens_of([_spec(table, "Chain")], table)

        for name in ("Chain", "Left", "Base"):
            result = solve_goal(_by_name(table, name).handle((T,)), table, givens)
            assert isinstance(result, Solved)
            assert result.given is not None

    def test_a_goal_no_given_provides_is_unsatisfied(self, table: TypeTable) -> None:
        givens = givens_of([_spec(table, "Left")], table)

        assert (
            _failure(solve_goal(_by_name(table, "Right").handle((T,)), table, givens))
            is GoalFailure.UNSATISFIED
        )
        assert (
            _failure(solve_goal(_by_name(table, "Left").handle((IntType(),)), table, givens))
            is GoalFailure.UNSATISFIED
        )

    def test_two_paths_to_one_goal_are_ambiguous(self, table: TypeTable) -> None:
        """``Top`` reaches ``Base`` through ``Left`` and through ``Right``."""
        givens = givens_of([_spec(table, "Top")], table)

        assert (
            _failure(solve_goal(_by_name(table, "Base").handle((T,)), table, givens))
            is GoalFailure.AMBIGUOUS
        )

    def test_two_entries_providing_one_goal_are_ambiguous(self, table: TypeTable) -> None:
        givens = givens_of([_spec(table, "Left"), _spec(table, "Right")], table)

        assert (
            _failure(solve_goal(_by_name(table, "Base").handle((T,)), table, givens))
            is GoalFailure.AMBIGUOUS
        )

    def test_an_unsolved_variable_is_unknown(self, table: TypeTable) -> None:
        goal = _by_name(table, "Base").handle((ArrayType(InferenceVarType()),))

        assert (
            _failure(solve_goal(goal, table, givens_of([_spec(table, "Base")], table)))
            is GoalFailure.UNKNOWN
        )

    def test_a_structural_trait_is_derived_from_the_type(self) -> None:
        table = TypeTable()
        eq_of_ints = table.builtin_trait(BuiltinTrait.EQ, (ArrayType(IntType()),))
        eq_of_vars = table.builtin_trait(BuiltinTrait.EQ, (ArrayType(T),))

        assert solve_goal(eq_of_ints, table, NO_GIVENS) == Solved(None)
        assert _failure(solve_goal(eq_of_vars, table, NO_GIVENS)) is GoalFailure.UNSATISFIED

    def test_a_structural_goal_over_an_unsolved_element_is_unknown(self) -> None:
        """Unknown arguments are reported before any derivation."""
        table = TypeTable()
        goal = table.builtin_trait(BuiltinTrait.EQ, (ArrayType(InferenceVarType()),))

        assert _failure(solve_goal(goal, table, NO_GIVENS)) is GoalFailure.UNKNOWN

    def test_a_goal_may_hold_when_solved_or_unknown_but_not_when_failed(
        self, table: TypeTable
    ) -> None:
        unknown = table.builtin_trait(BuiltinTrait.EQ, (InferenceVarType(),))

        assert goal_may_hold(table.builtin_trait(BuiltinTrait.EQ, (IntType(),)), table, NO_GIVENS)
        assert goal_may_hold(unknown, table, NO_GIVENS)
        assert not goal_may_hold(table.builtin_trait(BuiltinTrait.EQ, (T,)), table, NO_GIVENS)
        diamond = givens_of([_spec(table, "Top")], table)
        assert not goal_may_hold(_by_name(table, "Base").handle((T,)), table, diamond)

    def test_hashable_given_solves_eq_through_its_supertrait(self) -> None:
        table = TypeTable()
        _declare(table, "Eq", builtin=BuiltinTrait.EQ)
        _declare(table, "Hashable", ("Eq",), builtin=BuiltinTrait.HASHABLE)
        givens = givens_of([_spec(table, "Hashable")], table)
        eq_goal = table.builtin_trait(BuiltinTrait.EQ, (T,))

        assert isinstance(solve_goal(eq_goal, table, givens), Solved)
        assert _failure(solve_goal(eq_goal, table, NO_GIVENS)) is GoalFailure.UNSATISFIED

    def test_a_given_grants_a_nested_type_variable_by_the_rule_of_a_bare_one(self) -> None:
        table = TypeTable()
        _declare(table, "Eq", builtin=BuiltinTrait.EQ)
        _declare(table, "Hashable", ("Eq",), builtin=BuiltinTrait.HASHABLE)
        givens = givens_of([_spec(table, "Hashable")], table)

        for argument in (T, ArrayType(T), ArrayType(ArrayType(T))):
            goal = table.builtin_trait(BuiltinTrait.EQ, (argument,))
            assert isinstance(solve_goal(goal, table, givens), Solved)
        hashable_array = table.builtin_trait(BuiltinTrait.HASHABLE, (ArrayType(T),))
        assert _failure(solve_goal(hashable_array, table, givens)) is GoalFailure.UNSATISFIED

    def test_a_builtin_trait_reached_by_two_paths_is_solved_for_bare_and_nested_variables(
        self,
    ) -> None:
        """Builtin evidence is determined by the type, so a diamond is no ambiguity."""
        table = TypeTable()
        _declare(table, "Eq", builtin=BuiltinTrait.EQ)
        _declare(table, "L", ("Eq",))
        _declare(table, "R", ("Eq",))
        givens = givens_of([_spec(table, "L"), _spec(table, "R")], table)

        for argument in (T, ArrayType(T)):
            goal = table.builtin_trait(BuiltinTrait.EQ, (argument,))
            assert isinstance(solve_goal(goal, table, givens), Solved)

    def test_a_user_trait_reached_by_two_paths_stays_ambiguous(self) -> None:
        table = TypeTable()
        _declare(table, "Base")
        _declare(table, "L", ("Base",))
        _declare(table, "R", ("Base",))
        givens = givens_of([_spec(table, "L"), _spec(table, "R")], table)

        assert (
            _failure(solve_goal(_by_name(table, "Base").handle((T,)), table, givens))
            is GoalFailure.AMBIGUOUS
        )

    def test_a_builtin_given_in_a_declared_table_solves_a_host_goal(self) -> None:
        table = TypeTable()
        _declare(table, "Decodable", builtin=BuiltinTrait.DECODABLE)
        givens = givens_of([_spec(table, "Decodable")], table)

        assert isinstance(
            solve_goal(table.builtin_trait(BuiltinTrait.DECODABLE, (T,)), table, givens), Solved
        )
        goal = table.builtin_trait(BuiltinTrait.DECODABLE, (T,))
        assert _failure(solve_goal(goal, table, NO_GIVENS)) is GoalFailure.UNSATISFIED


class TestFixingTypeVars:
    def test_a_variable_lacking_the_trait_is_named_when_constraining_it_helps(
        self, table: TypeTable
    ) -> None:
        goal = table.builtin_trait(BuiltinTrait.EQ, (ArrayType(T),))
        assert fixing_type_vars(goal, table, NO_GIVENS) == ("T",)

    def test_nothing_is_named_when_the_variable_already_has_the_trait(
        self, table: TypeTable
    ) -> None:
        eq = table.builtin_trait(BuiltinTrait.EQ, (T,))
        givens = givens_of([ConstraintSpec(eq)], table)
        failing = table.builtin_trait(BuiltinTrait.HASHABLE, (ArrayType(T),))
        assert fixing_type_vars(failing, table, givens) == ()

    def test_nothing_is_named_when_constraining_would_not_help(self, table: TypeTable) -> None:
        fn_array = ArrayType(FunctionType(params=(T,), result=T))
        goal = table.builtin_trait(BuiltinTrait.EQ, (fn_array,))
        assert fixing_type_vars(goal, table, NO_GIVENS) == ()

    def test_a_goal_over_several_arguments_names_nothing(self, table: TypeTable) -> None:
        pair = _by_name(table, "Base").handle((T, T))
        assert fixing_type_vars(pair, table, NO_GIVENS) == ()


class TestBuiltinIdentity:
    def test_a_builtin_trait_is_the_declaration_the_table_indexes(self) -> None:
        table = TypeTable()
        eq = _declare(table, "Eq", builtin=BuiltinTrait.EQ)

        assert table.builtin_trait(BuiltinTrait.EQ, (T,)) == eq.handle((T,))
        assert table.builtin_trait_kind(eq.handle((IntType(),))) is BuiltinTrait.EQ

    def test_a_table_without_the_declaration_falls_back_to_a_reserved_identity(self) -> None:
        table = TypeTable()
        goals = {kind: table.builtin_trait(kind, (T,)) for kind in BuiltinTrait}

        assert len({goal.decl_id for goal in goals.values()}) == len(BuiltinTrait)
        for kind, goal in goals.items():
            assert table.builtin_trait_kind(goal) is kind

    def test_a_user_trait_is_no_builtin_trait(self, table: TypeTable) -> None:
        assert table.builtin_trait_kind(_by_name(table, "Left").handle((T,))) is None

    def test_the_index_survives_forks_and_merges(self) -> None:
        table = TypeTable()
        fork = table.fork()
        eq = _declare(fork, "Eq", builtin=BuiltinTrait.EQ)
        assert table.builtin_trait(BuiltinTrait.EQ).decl_id != eq.decl_node_id

        table.merge_from(fork)

        assert table.builtin_trait(BuiltinTrait.EQ) == eq.handle()
        assert table.fork().builtin_trait(BuiltinTrait.EQ) == eq.handle()


class TestCrossModuleTraitShells:
    @pytest.mark.parametrize(("child", "parent"), [("aaa", "zzz"), ("zzz", "aaa")])
    def test_supertraits_resolve_across_modules_in_any_build_order(
        self, tmp_path: Path, child: str, parent: str
    ) -> None:
        checked = check_program(
            resolve_program(
                make_graph_from_files(
                    tmp_path,
                    {
                        "entry": f"import {child}\n()",
                        child: f"import {parent}\ntrait Child[A] extends {parent}::Parent[A]\n",
                        parent: "trait Parent[A]\n",
                    },
                )
            )
        )

        table = checked.modules[checked.entry_id].type_env.type_table
        by_name = {trait.name: trait for trait in table.traits()}
        assert by_name["Child"].supertraits == (by_name["Parent"].handle((TypeVarType("A"),)),)
        assert by_name["Parent"].supertraits == ()


class TestSupertraitCycles:
    def test_an_acyclic_hierarchy_has_no_cycle(self, table: TypeTable) -> None:
        assert supertrait_cycle(table.traits()) == ()

    def test_a_trait_extending_itself_is_a_cycle(self) -> None:
        loop = TraitDef("Loop", ENTRY_ID, (), 7001, ("A",))
        loop = TraitDef("Loop", ENTRY_ID, (), 7001, ("A",), supertraits=(loop.handle((T,)),))

        assert supertrait_cycle([loop]) == (loop,)

    def test_mutually_extending_traits_are_both_reported_in_declaration_order(self) -> None:
        first = TraitDef("First", ENTRY_ID, (), 7002, ("A",))
        second = TraitDef("Second", ENTRY_ID, (), 7003, ("A",), supertraits=(first.handle((T,)),))
        first = TraitDef("First", ENTRY_ID, (), 7002, ("A",), supertraits=(second.handle((T,)),))
        outside = TraitDef("Outside", ENTRY_ID, (), 7004, ("A",))

        assert supertrait_cycle([second, outside, first]) == (first, second)


class TestTraitHandlesAreNotData:
    def test_a_trait_satisfies_no_structural_trait(self, table: TypeTable) -> None:
        goal = _by_name(table, "Base").handle((IntType(),))

        assert not satisfies(goal, BuiltinTrait.EQ, table, no_type_var_satisfies)

    def test_a_trait_is_neither_json_nor_a_cast_target(self, table: TypeTable) -> None:
        goal = _by_name(table, "Base").handle((IntType(),))

        assert not is_json_convertible(goal, table)
        assert cast_classification(IntType(), goal, table).name == "STATIC_ERROR"

    def test_a_trait_handle_is_a_type_with_children(self, table: TypeTable) -> None:
        goal = _by_name(table, "Base").handle((IntType(),))

        assert isinstance(goal, TraitType)
        assert goal.kind == "trait"
        assert repr(goal) == "Base[int]"
        assert type_children(goal) == (IntType(),)
        assert replace_type_children(goal, (TextType(),)) == _by_name(table, "Base").handle(
            (TextType(),)
        )
