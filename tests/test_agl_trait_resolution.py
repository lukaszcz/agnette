"""Trait semantics and compiler regressions for large supertrait hierarchies."""

from __future__ import annotations

from pathlib import Path

import pytest

import agnette.agl.semantics.traits as trait_semantics
from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.ir.reserved_nominals import RESERVED_TRAIT_IDS
from agnette.agl.modules.ids import ENTRY_ID
from agnette.agl.scope.program import resolve_program
from agnette.agl.semantics.traits import (
    NO_GIVENS,
    Applicability,
    ConstraintSpec,
    GoalFailure,
    InheritedMemberIndex,
    InheritedMembers,
    Solved,
    Unsolved,
    entailed_entries,
    fixing_type_vars,
    givens_of,
    goal_may_hold,
    solve_goal,
    supertrait_cycle,
    trait_applicability,
)
from agnette.agl.semantics.type_table import (
    TraitBinding,
    TraitDef,
    TraitMember,
    TypeDef,
    TypeTable,
    cast_classification,
    create_seeded_type_table,
    is_json_convertible,
    no_builtin_given,
    satisfies,
)
from agnette.agl.semantics.types import (
    ArrayType,
    DictType,
    FunctionType,
    InferenceVarType,
    IntType,
    TextType,
    TraitType,
    Type,
    TypeVarType,
    replace_type_children,
    type_children,
)
from agnette.agl.syntax.nodes import static_trait_items
from agnette.agl.typecheck.env import AglTypeError
from agnette.agl.typecheck.program import check_program
from tests.agl.ir_harness import make_graph_from_files
from tests.agl.module_graph import resolve_and_check_entry

T = TypeVarType("T")
_NEXT_ID = iter(range(5000, 6000))


def _declare(
    table: TypeTable,
    name: str,
    *supertraits: tuple[str, ...],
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
    table = create_seeded_type_table()
    _declare(table, "Base")
    _declare(table, "Left", ("Base",))
    _declare(table, "Right", ("Base",))
    _declare(table, "Top", ("Left",), ("Right",))
    _declare(table, "Chain", ("Left",))
    return table


def _specialized_hierarchy(levels: int, *, leaf: str = "trait T0[A]") -> str:
    return (
        "\n".join(
            f"trait T{i}[A] extends T{i - 1}[array[A]], T{i - 1}[dict[text, A]]"
            for i in range(levels, 0, -1)
        )
        + f"\n{leaf}\n"
    )


class TestTraitRegistry:
    def test_inherited_member_with_multiple_paths_is_listed_once_but_ambiguous(self) -> None:
        table = TypeTable()
        member = TraitMember("show", next(_NEXT_ID), False)
        base = TraitDef("Base", ENTRY_ID, (), next(_NEXT_ID), ("A",), members=(member,))
        table.register_trait(base)
        _declare(table, "Left", ("Base",))
        _declare(table, "Right", ("Base",))
        top = _declare(table, "Top", ("Left",), ("Right",), ("Base",))

        assert InheritedMemberIndex(table).of(top) == InheritedMembers(
            {"show": base.handle((TypeVarType("A"),))}, None
        )
        assert trait_semantics.find_trait_member(top, "show", table) is GoalFailure.AMBIGUOUS

    def test_the_first_of_several_inherited_member_clashes_is_reported(self) -> None:
        table = TypeTable()
        members = tuple(TraitMember(name, next(_NEXT_ID), False) for name in ("f", "g"))
        base = TraitDef("Base", ENTRY_ID, (), next(_NEXT_ID), ("A",), members=members)
        table.register_trait(base)
        top = TraitDef(
            "Top",
            ENTRY_ID,
            (),
            next(_NEXT_ID),
            ("A",),
            supertraits=(base.handle((IntType(),)), base.handle((TextType(),))),
        )
        table.register_trait(top)

        assert InheritedMemberIndex(table).of(top).clash == (
            "f",
            base.handle((IntType(),)),
            base.handle((TextType(),)),
        )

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

    def test_inherited_members_prune_empty_specialized_branches(self) -> None:
        levels = 19
        resolve_and_check_entry(
            _specialized_hierarchy(levels) + "trait Base[A]\n"
            "  def show(value: A) -> text\n"
            f"trait Top[A] extends T{levels}[A], Base[array[A]]\n"
            "def forward[A]{t: Top[A]}(value: array[A]) -> text = t.show(value)\n"
        )

    def test_inherited_members_preserve_shared_type_arguments(self) -> None:
        # The CPU budget guards against hashing the unfolded tree of each argument.
        source = [
            "trait Base[A]\n  def show(value: A) -> text",
            "trait Left[A] extends Base[dict[A, A]]",
            "trait Right[A] extends Base[dict[A, A]]",
            "trait T0[A] extends Left[A], Right[A]",
        ]
        source.extend(f"trait T{i}[A] extends T{i - 1}[dict[A, A]]" for i in range(1, 29))
        resolve_and_check_entry("\n".join(source) + "\n")

    def test_inherited_member_collision_stops_specialized_supertrait_walk(self) -> None:
        source = _specialized_hierarchy(16) + "  def show(value: A) -> text\n"

        with pytest.raises(AglTypeError) as raised:
            resolve_and_check_entry(source)

        span = raised.value.span
        assert span is not None
        assert source[span.start_offset : span.end_offset] == source.splitlines()[0]


class TestGivens:
    @pytest.mark.parametrize(
        ("call", "base_first"), [("g.show(value)", True), ("value.describe()", False)]
    )
    def test_methods_through_a_deep_supertrait_chain(self, call: str, base_first: bool) -> None:
        depth = 999
        traits = ["trait T0[A]\n  def show(self) -> text"]
        traits.extend(f"trait T{i}[A] extends T{i - 1}[A]" for i in range(1, depth + 1))
        source = traits if base_first else traits[::-1]
        source.extend(
            [
                "def T0::describe(self) -> text = self.show()",
                f"def forward[A]{{g: T{depth}[A]}}(value: A) -> text = {call}",
            ]
        )

        resolve_and_check_entry("\n".join(source) + "\n")

    def test_method_lookup_ignores_specializations_that_do_not_affect_the_receiver(self) -> None:
        # The suite CPU budget guards against expanding all specializations.
        levels = 18
        source = [
            "trait Base[R, X]",
            "trait Unrelated[A]",
            "trait T0[A, B] extends Unrelated[A], Base[array[B], A]",
        ]
        for level in range(1, levels + 1):
            source.append(
                f"trait T{level}[A, B] extends "
                f"T{level - 1}[array[A], B], T{level - 1}[dict[text, A], B]"
            )
        argument = "array[" * levels + "int" + "]" * levels
        source.extend(
            [
                "def Base::pick[X](self, x: X) -> X = x",
                f"def forward[T]{{T{levels}[int, T]}}(v: array[T], x: {argument}) -> {argument} =",
                "  v.pick(x)",
            ]
        )

        table = resolve_and_check_entry("\n".join(source) + "\n").type_env.type_table
        base = _by_name(table, "Base")
        given = _by_name(table, f"T{levels}").handle((IntType(), T))
        givens = givens_of([ConstraintSpec(given), _spec(table, "Unrelated")], table)
        for receiver, expected in (
            (ArrayType(T), Applicability.DEFINITELY),
            (ArrayType(InferenceVarType()), Applicability.POSSIBLY),
            (DictType(TextType(), InferenceVarType()), Applicability.NO),
        ):
            assert trait_applicability(base.decl_node_id, receiver, table, givens, ()) is expected

    def test_method_lookup_reaches_an_unsolved_part_through_several_supertraits(self) -> None:
        table = resolve_and_check_entry(
            "trait Base[A]\n"
            "trait Middle[A] extends Base[array[A]]\n"
            "trait Derived[A] extends Middle[Option[A]]\n"
        ).type_env.type_table
        base = _by_name(table, "Base")
        givens = givens_of([_spec(table, "Derived")], table)

        for receiver, expected in (
            (ArrayType(InferenceVarType()), Applicability.POSSIBLY),
            (ArrayType(ArrayType(InferenceVarType())), Applicability.NO),
        ):
            assert trait_applicability(base.decl_node_id, receiver, table, givens, ()) is expected

    def test_method_lookup_prunes_incompatible_receiver_specializations(self) -> None:
        # The CPU budget guards against expanding the wrapping branches before the direct Base.
        levels = 20
        table = resolve_and_check_entry(
            _specialized_hierarchy(levels, leaf="trait T0[A] extends Base[A, text]")
            + "trait Base[R, X]\n"
            f"trait Top[A] extends T{levels}[A], Base[A, int]\n"
            "def Base::pick[X](self, x: X) -> X = x\n"
            "def forward[A]{Top[A]}(x: A) -> int = x.pick(1)\n"
        ).type_env.type_table
        base = _by_name(table, "Base")
        given = _by_name(table, "Top").handle((DictType(TextType(), IntType()),))
        givens = givens_of([ConstraintSpec(given)], table)
        assert (
            trait_applicability(
                base.decl_node_id, DictType(InferenceVarType(), IntType()), table, givens, ()
            )
            is Applicability.POSSIBLY
        )

    def test_method_lookup_preserves_shared_receiver_unknowns(self) -> None:
        table = resolve_and_check_entry(
            "trait Base[R, X]\n"
            "trait Via[A, B] extends Base[dict[A, B], int], Base[dict[A, B], text]\n"
        ).type_env.type_table
        base = _by_name(table, "Base")
        given = _by_name(table, "Via").handle((TextType(), IntType()))
        givens = givens_of([ConstraintSpec(given)], table)
        unknown = InferenceVarType()
        assert (
            trait_applicability(base.decl_node_id, DictType(unknown, unknown), table, givens, ())
            is Applicability.NO
        )

    def test_irrelevant_specialized_supertraits_are_not_expanded(self) -> None:
        table = TypeTable()
        root = parent = _declare(table, "Root")
        a = TypeVarType("A")
        argument: Type = T
        levels = 19
        for index in range(levels):
            parent = TraitDef(
                f"Branch{index}",
                ENTRY_ID,
                (),
                next(_NEXT_ID),
                ("A",),
                supertraits=(
                    parent.handle((DictType(IntType(), a),)),
                    parent.handle((ArrayType(a),)),
                ),
            )
            table.register_trait(parent)
            argument = ArrayType(argument)
        unrelated = _declare(table, "Unrelated")
        spec = ConstraintSpec(parent.handle((T,)))
        givens = givens_of([spec], table)
        assert (
            _failure(solve_goal(unrelated.handle((T,)), table, givens)) is GoalFailure.UNSATISFIED
        )
        assert trait_semantics.find_trait_member(parent, "missing", table) is None

        goal = root.handle((argument,))
        solution = solve_goal(goal, table, givens)
        assert isinstance(solution, Solved) and solution.given is not None
        assert [step.position for step in solution.given.path] == [1] * levels
        assert entailed_entries([ConstraintSpec(goal), spec], table) == ((0, 1),)

    def test_exact_lookup_prunes_independent_argument_swaps(self) -> None:
        # Each level doubles the inverse argument combinations, but only the path
        # that takes every swap provides the goal. The suite CPU budget guards lookup.
        levels = 20
        args = [f"A{i}" for i in range(2 * levels)]
        params = ", ".join(args)
        source = [f"trait T0[{params}]"]
        for level in range(levels):
            swapped = args.copy()
            i = 2 * level
            swapped[i], swapped[i + 1] = swapped[i + 1], swapped[i]
            source.append(
                f"trait T{level + 1}[{params}] extends "
                f"T{level}[{params}], T{level}[{', '.join(swapped)}]"
            )

        goal = ", ".join(args[i ^ 1] for i in range(len(args)))
        source.append(f"def need[{params}]{{T0[{params}]}}() -> unit = ()")
        source.append(f"def forward[{params}]{{T{levels}[{params}]}}() -> unit = need::[{goal}]()")
        resolve_and_check_entry("\n".join(source) + "\n")

    @pytest.mark.parametrize(
        "lookup", ["need::[{type}]()", "value.below()"], ids=["goal", "selection"]
    )
    def test_lookup_prunes_supertraits_differing_in_aliases(self, lookup: str) -> None:
        # Every path reaches another alias chain, and only one the chain asked for. The suite
        # CPU budget guards against walking them all.
        levels = 20
        spelled = "P[" * levels + "A" + "]" * levels
        source = [
            "type P[T] = T\ntype Q[T] = T\ntrait Base[A]",
            "def Base::below(self) -> unit = ()",
            "trait L0[A] extends Base[A]\ntrait R0[A] extends Base[A]",
        ]
        source.extend(
            f"trait {side}{i}[A] extends L{i - 1}[P[A]], R{i - 1}[Q[A]]"
            for i in range(1, levels + 1)
            for side in ("L", "R")
        )
        source.append("def need[A]{Base[A]}() -> unit = ()")
        source.append(
            f"def forward[A]{{L{levels}[A]}}(value: {spelled}) -> unit = "
            + lookup.format(type=spelled)
        )
        resolve_and_check_entry("\n".join(source) + "\n")

    def test_exact_lookup_checks_argument_combinations_on_each_path(self) -> None:
        table = TypeTable()
        params = ("A", "B")
        a, b = (TypeVarType(name) for name in params)
        root = TraitDef("Root", ENTRY_ID, (), next(_NEXT_ID), params)
        goal = root.handle((TextType(), IntType()))
        middle = TraitDef(
            "Middle",
            ENTRY_ID,
            (),
            next(_NEXT_ID),
            params,
            supertraits=(root.handle((a, b)), root.handle((b, a))),
        )
        top = TraitDef(
            "Top",
            ENTRY_ID,
            (),
            next(_NEXT_ID),
            ("A",),
            supertraits=(root.handle((a, a)), middle.handle((a, a)), goal),
        )
        for definition in (root, middle, top):
            table.register_trait(definition)

        givens = givens_of([ConstraintSpec(top.handle((TextType(),)))], table)
        solution = solve_goal(goal, table, givens)
        assert isinstance(solution, Solved) and solution.given is not None
        assert [step.position for step in solution.given.path] == [2]

    def test_exact_lookup_ignores_specializations_of_discarded_arguments(self) -> None:
        table = TypeTable()
        params = ("A", "B", "C")
        a, b, c = (TypeVarType(name) for name in params)
        root = TraitDef("Root", ENTRY_ID, (), next(_NEXT_ID), params[:2])
        table.register_trait(root)
        parent = TraitDef(
            "Middle",
            ENTRY_ID,
            (),
            next(_NEXT_ID),
            params,
            supertraits=(root.handle((a, b)), root.handle((b, a))),
        )
        table.register_trait(parent)
        # The suite CPU budget guards against walking all paths to the impossible goal.
        for index in range(19):
            parent = TraitDef(
                f"Branch{index}",
                ENTRY_ID,
                (),
                next(_NEXT_ID),
                params,
                supertraits=(
                    parent.handle((a, b, ArrayType(c))),
                    parent.handle((a, b, DictType(TextType(), c))),
                ),
            )
            table.register_trait(parent)

        # Each argument passes the filter independently, but no path provides both.
        goal = root.handle((TextType(), IntType()))
        givens = givens_of([ConstraintSpec(parent.handle((TextType(), TextType(), T)))], table)
        assert _failure(solve_goal(goal, table, givens)) is GoalFailure.UNSATISFIED

    def test_a_supertrait_path_can_drop_arguments(self) -> None:
        table = TypeTable()
        base = _declare(table, "Base")
        a = TypeVarType("A")
        mid = TraitDef(
            "Mid", ENTRY_ID, (), next(_NEXT_ID), ("A", "B"), supertraits=(base.handle((a,)),)
        )
        table.register_trait(mid)
        top = TraitDef(
            "Top",
            ENTRY_ID,
            (),
            next(_NEXT_ID),
            ("A",),
            supertraits=(mid.handle((a, ArrayType(a))), mid.handle((a, DictType(IntType(), a)))),
        )
        table.register_trait(top)
        givens = givens_of([ConstraintSpec(top.handle((T,)))], table)

        assert _failure(solve_goal(base.handle((T,)), table, givens)) is GoalFailure.AMBIGUOUS

    def test_nested_diamonds_keep_only_paths_needed_for_ambiguity(self) -> None:
        table = TypeTable()
        _declare(table, "Base")
        parent = "Base"
        for index in range(8):
            left, right, top = (f"{side}{index}" for side in ("Left", "Right", "Top"))
            _declare(table, left, (parent,))
            _declare(table, right, (parent,))
            _declare(table, top, (left,), (right,))
            parent = top

        givens = givens_of([_spec(table, parent)], table)

        assert len(givens.entries) <= 2 * (1 + 3 * 8)
        base = _by_name(table, "Base")
        assert _failure(solve_goal(base.handle((T,)), table, givens)) is GoalFailure.AMBIGUOUS
        assert (
            trait_applicability(base.decl_node_id, T, table, givens, frozenset())
            is Applicability.DEFINITELY
        )

    def test_an_entry_gives_each_supertrait_along_its_path(self, table: TypeTable) -> None:
        givens = givens_of([_spec(table, "Top")], table)

        def path(name: str) -> tuple[int, list[tuple[int, int]]]:
            solved = solve_goal(_by_name(table, name).handle((T,)), table, givens)
            assert isinstance(solved, Solved)
            assert solved.given is not None
            return solved.given.entry, [(step.trait, step.position) for step in solved.given.path]

        top = _by_name(table, "Top").decl_node_id

        assert path("Top") == (0, [])
        assert path("Left") == (0, [(top, 0)])
        assert path("Right") == (0, [(top, 1)])

    def test_supertraits_apply_the_entry_arguments(self) -> None:
        table = TypeTable()
        _declare(table, "Base")
        _declare(table, "Mid", ("Base",))

        givens = givens_of([_spec(table, "Mid", TypeVarType("K"))], table)
        base = _by_name(table, "Base")
        assert isinstance(solve_goal(base.handle((TypeVarType("K"),)), table, givens), Solved)
        assert (
            _failure(solve_goal(base.handle((TypeVarType("T"),)), table, givens))
            is GoalFailure.UNSATISFIED
        )


class TestEntailment:
    def test_an_entry_a_later_supertrait_provides_is_entailed(self, table: TypeTable) -> None:
        constraints = [_spec(table, "Base"), _spec(table, "Chain")]

        assert entailed_entries(constraints, table) == ((0, 1),)

    def test_unrelated_or_differently_applied_entries_entail_nothing(
        self, table: TypeTable
    ) -> None:
        constraints = [_spec(table, "Base", TypeVarType("U")), _spec(table, "Chain")]

        assert entailed_entries(constraints, table) == ()
        assert (
            entailed_entries([_spec(table, "Base"), _spec(table, "Base", TypeVarType("U"))], table)
            == ()
        )

    def test_entailment_preserves_entry_order_and_multiple_paths(self, table: TypeTable) -> None:
        u = TypeVarType("U")
        constraints = [
            _spec(table, "Top"),
            _spec(table, "Base"),
            _spec(table, "Left"),
            _spec(table, "Base", u),
            _spec(table, "Top", u),
        ]

        assert entailed_entries(constraints, table) == (
            (1, 0),
            (1, 0),
            (2, 0),
            (1, 2),
            (3, 4),
            (3, 4),
        )

    def test_no_entailment_among_many_unrelated_entries(self) -> None:
        table = TypeTable()
        # The suite CPU budget guards against rescanning the traits for each pair.
        constraints = [
            ConstraintSpec(_declare(table, f"Independent{i}").handle((T,))) for i in range(640)
        ]

        assert entailed_entries(constraints, table) == ()


class TestGoalResolution:
    def test_a_given_solves_its_own_goal_and_its_supertraits(self, table: TypeTable) -> None:
        givens = givens_of([_spec(table, "Chain")], table)

        for steps, name in enumerate(("Chain", "Left", "Base")):
            result = solve_goal(_by_name(table, name).handle((T,)), table, givens)
            assert isinstance(result, Solved)
            assert result.given is not None
            assert (result.given.entry, len(result.given.path)) == (0, steps)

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
        table = create_seeded_type_table()
        eq_of_ints = table.builtin_trait(BuiltinTrait.EQ, (ArrayType(IntType()),))
        eq_of_vars = table.builtin_trait(BuiltinTrait.EQ, (ArrayType(T),))

        assert solve_goal(eq_of_ints, table, NO_GIVENS) == Solved(None)
        assert _failure(solve_goal(eq_of_vars, table, NO_GIVENS)) is GoalFailure.UNSATISFIED

    def test_a_structural_goal_over_an_unsolved_element_is_unknown(self) -> None:
        """Unknown arguments are reported before any derivation."""
        table = create_seeded_type_table()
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

    @pytest.mark.parametrize(
        ("kind", "receiver", "expected"),
        [
            (BuiltinTrait.EQ, ArrayType(InferenceVarType()), Applicability.POSSIBLY),
            (BuiltinTrait.EQ, DictType(T, InferenceVarType()), Applicability.NO),
            (BuiltinTrait.HASHABLE, ArrayType(InferenceVarType()), Applicability.NO),
            (
                BuiltinTrait.DECODABLE,
                DictType(InferenceVarType(), IntType()),
                Applicability.POSSIBLY,
            ),
            (
                BuiltinTrait.DECODABLE,
                DictType(ArrayType(IntType()), InferenceVarType()),
                Applicability.NO,
            ),
        ],
    )
    def test_builtin_method_applicability_on_partial_types(
        self, kind: BuiltinTrait, receiver: Type, expected: Applicability
    ) -> None:
        table = create_seeded_type_table()
        trait = table.builtin_trait(kind, (receiver,)).decl_id
        assert trait_applicability(trait, receiver, table, NO_GIVENS, frozenset()) is expected

    def test_possible_hashable_method_does_not_commit_a_hashable_proof(self) -> None:
        table = create_seeded_type_table()
        failure = TypeDef(kind="exception", name="Failure", module_id=ENTRY_ID, decl_node_id=501)
        pair = TypeDef(
            kind="record",
            name="Pair",
            module_id=ENTRY_ID,
            decl_node_id=502,
            type_params=("A", "B"),
            fields=(("first", TypeVarType("A")), ("second", TypeVarType("B"))),
        )
        table.register(failure)
        table.register(pair)
        receiver = pair.record_handle((failure.exception_handle(), InferenceVarType()))
        trait = table.builtin_trait(BuiltinTrait.HASHABLE, (receiver,)).decl_id

        assert trait_applicability(trait, receiver, table, NO_GIVENS, frozenset()) is (
            Applicability.POSSIBLY
        )
        assert not table.hashable_proofs

    def test_a_matching_given_can_keep_a_builtin_method_applicable(self) -> None:
        table = create_seeded_type_table()
        callback = FunctionType((IntType(),), IntType())
        given = table.builtin_trait(BuiltinTrait.EQ, (DictType(T, callback),))
        givens = givens_of([ConstraintSpec(given)], table)
        receiver = DictType(InferenceVarType(), callback)

        assert (
            trait_applicability(given.decl_id, receiver, table, givens, frozenset())
            is Applicability.POSSIBLY
        )

    def test_hashable_given_solves_eq_through_its_supertrait(self) -> None:
        table = create_seeded_type_table()
        givens = givens_of(
            [ConstraintSpec(table.builtin_trait(BuiltinTrait.HASHABLE, (T,)))], table
        )
        eq_goal = table.builtin_trait(BuiltinTrait.EQ, (T,))

        assert isinstance(solve_goal(eq_goal, table, givens), Solved)
        assert _failure(solve_goal(eq_goal, table, NO_GIVENS)) is GoalFailure.UNSATISFIED

    def test_a_given_grants_a_nested_type_variable_by_the_rule_of_a_bare_one(self) -> None:
        table = create_seeded_type_table()
        givens = givens_of(
            [ConstraintSpec(table.builtin_trait(BuiltinTrait.HASHABLE, (T,)))], table
        )

        for argument in (T, ArrayType(T), ArrayType(ArrayType(T))):
            goal = table.builtin_trait(BuiltinTrait.EQ, (argument,))
            assert isinstance(solve_goal(goal, table, givens), Solved)
        hashable_array = table.builtin_trait(BuiltinTrait.HASHABLE, (ArrayType(T),))
        assert _failure(solve_goal(hashable_array, table, givens)) is GoalFailure.UNSATISFIED

    def test_a_builtin_trait_reached_by_two_paths_is_solved_for_bare_and_nested_variables(
        self,
    ) -> None:
        """Builtin evidence is determined by the type, so a diamond is no ambiguity."""
        table = create_seeded_type_table()
        eq = table.builtin_trait(BuiltinTrait.EQ, (TypeVarType("A"),))
        for name in ("L", "R"):
            table.register_trait(
                TraitDef(name, ENTRY_ID, (), next(_NEXT_ID), ("A",), supertraits=(eq,))
            )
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

    def test_a_builtin_given_solves_a_host_goal(self) -> None:
        table = create_seeded_type_table()
        givens = givens_of(
            [ConstraintSpec(table.builtin_trait(BuiltinTrait.DECODABLE, (T,)))], table
        )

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
    @pytest.mark.parametrize("kind", list(BuiltinTrait))
    def test_a_seeded_table_has_one_def_per_builtin_trait_at_its_reserved_id(
        self, kind: BuiltinTrait
    ) -> None:
        table = create_seeded_type_table()
        reserved = RESERVED_TRAIT_IDS[kind]
        goal = table.builtin_trait(kind, (T,))

        assert goal.decl_id == reserved
        assert table.traits_by_id()[reserved].builtin is kind
        assert table.builtin_trait_kind(goal) is kind
        assert sum(trait.builtin is kind for trait in table.traits()) == 1
        assert (
            table.trait_named(table.traits_by_id()[reserved].declaration_key)
            is table.traits_by_id()[reserved]
        )

    def test_the_reserved_defs_carry_the_contract_supertraits_without_std(self) -> None:
        table = create_seeded_type_table()
        hashable = table.builtin_trait(BuiltinTrait.HASHABLE, (T,))
        eq = table.builtin_trait(BuiltinTrait.EQ, (T,))

        (supertrait,) = table.traits_by_id()[hashable.decl_id].supertraits
        assert supertrait.decl_id == eq.decl_id
        assert isinstance(
            solve_goal(eq, table, givens_of([ConstraintSpec(hashable)], table)), Solved
        )

    def test_a_user_trait_is_no_builtin_trait(self, table: TypeTable) -> None:
        assert table.builtin_trait_kind(_by_name(table, "Left").handle((T,))) is None

    def test_the_defs_survive_forks_and_merges(self) -> None:
        table = create_seeded_type_table()
        fork = table.fork()
        eq = table.builtin_trait(BuiltinTrait.EQ)

        assert fork.builtin_trait(BuiltinTrait.EQ) == eq
        merged = create_seeded_type_table()
        merged.merge_from(fork)
        assert merged.builtin_trait_kind(eq) is BuiltinTrait.EQ

    def test_a_declaration_binds_to_the_reserved_def_and_the_binding_travels(self) -> None:
        table = create_seeded_type_table()
        key = (ENTRY_ID, ("Kit",), "Eq")
        table.bind_builtin_trait(TraitBinding(7001, key, BuiltinTrait.EQ))
        reserved = RESERVED_TRAIT_IDS[BuiltinTrait.EQ]

        assert table.trait_declared_at(7001) is table.traits_by_id()[reserved]
        assert table.trait_named(key) is table.traits_by_id()[reserved]
        for copy in (table.fork(), _merged(table)):
            assert copy.trait_declared_at(7001) is copy.traits_by_id()[reserved]
            assert copy.trait_named(key) is copy.traits_by_id()[reserved]

    def test_a_rewound_binding_gives_the_name_path_back(self) -> None:
        previous = create_seeded_type_table()
        table = previous.fork()
        key = (ENTRY_ID, ("Kit",), "Eq")
        table.bind_builtin_trait(TraitBinding(7001, key, BuiltinTrait.EQ))

        table.rewind_name_from(previous, key)

        assert table.trait_named(key) is None


def _merged(source: TypeTable) -> TypeTable:
    merged = create_seeded_type_table()
    merged.merge_from(source)
    return merged


class TestStdlibBuiltinIdentity:
    @pytest.mark.parametrize("kind", list(BuiltinTrait))
    def test_the_stdlib_declaration_is_the_reserved_def(
        self, tmp_path: Path, kind: BuiltinTrait
    ) -> None:
        checked = check_program(resolve_program(make_graph_from_files(tmp_path, {"entry": "()"})))
        table = checked.modules[checked.entry_id].type_env.type_table

        reserved = RESERVED_TRAIT_IDS[kind]
        declarations = [
            trait
            for module_id, module in checked.modules.items()
            if module_id.is_standard_library
            for trait in static_trait_items(module.resolved.program.body.items)
            if trait.is_builtin and trait.name == kind.value
        ]

        assert len(declarations) == 1
        resolved = table.trait_declared_at(declarations[0].node_id)
        assert resolved is not None
        assert resolved.decl_node_id == reserved
        assert sum(trait.builtin is kind for trait in table.traits()) == 1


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

        assert not satisfies(goal, BuiltinTrait.EQ, table, no_builtin_given)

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
