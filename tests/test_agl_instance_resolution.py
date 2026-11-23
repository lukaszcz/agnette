"""Unit tests for one-way head matching and goal solving through instances."""

from __future__ import annotations

from itertools import count

from agnette.agl.modules.ids import ENTRY_ID, ModuleId
from agnette.agl.semantics.evidence import InstanceEv, evidence_term, instance_decls, instance_reads
from agnette.agl.semantics.instances import head_covers_receiver, match_head
from agnette.agl.semantics.traits import (
    NO_GIVENS,
    ConstraintSpec,
    GoalFailure,
    InstanceUse,
    Solved,
    Unsolved,
    givens_of,
    solve_goal,
)
from agnette.agl.semantics.type_table import InstanceDef, TraitDef, TypeTable
from agnette.agl.semantics.types import (
    ArrayType,
    BoolType,
    DictType,
    InferenceVarType,
    IntType,
    TextType,
    TraitType,
    Type,
    TypeVarType,
)

A, B = TypeVarType("A"), TypeVarType("B")
_IDS = count(9000)
_OTHER = ModuleId.from_path("other")


def _trait(table: TypeTable, name: str) -> TraitDef:
    definition = TraitDef(
        name=name,
        module_id=ENTRY_ID,
        scope_path=(),
        decl_node_id=next(_IDS),
        type_params=("A",),
        supertraits=(),
        builtin=None,
    )
    table.register_trait(definition)
    return definition


def _instance(
    table: TypeTable,
    trait: TraitDef,
    argument: Type,
    *,
    params: tuple[str, ...] = (),
    context: tuple[TraitType, ...] = (),
    module: ModuleId = ENTRY_ID,
) -> InstanceDef:
    node_id = next(_IDS)
    instance = InstanceDef(
        name=f"instance {trait.name}#{node_id}",
        module_id=module,
        scope_path=(),
        decl_node_id=node_id,
        type_params=params,
        context=tuple(ConstraintSpec(goal) for goal in context),
        head=trait.handle((argument,)),
        is_named=False,
        display_name=f"instance {trait.name}#{node_id}",
        is_block=True,
    )
    table.register_instance(instance)
    return instance


def _visible(*instances: InstanceDef) -> frozenset[tuple[ModuleId, tuple[str, ...], str]]:
    return frozenset(i.declaration_key for i in instances)


class TestMatchHead:
    def test_a_parameter_binds_to_what_it_faces(self) -> None:
        show = TraitDef("Show", ENTRY_ID, (), 1, ("A",), (), None)
        head = show.handle((ArrayType(A),))
        assert match_head(head, ("A",), show.handle((ArrayType(IntType()),))) == {"A": IntType()}

    def test_a_different_shape_does_not_match(self) -> None:
        show = TraitDef("Show", ENTRY_ID, (), 1, ("A",), (), None)
        assert match_head(show.handle((IntType(),)), (), show.handle((TextType(),))) is None
        head = show.handle((ArrayType(A),))
        assert match_head(head, ("A",), show.handle((IntType(),))) is None

    def test_a_repeated_parameter_must_bind_consistently(self) -> None:
        pair = TraitDef("Pair", ENTRY_ID, (), 2, ("A",), (), None)
        head = pair.handle((DictType(A, A),))
        assert match_head(head, ("A",), pair.handle((DictType(IntType(), IntType()),))) is not None
        assert match_head(head, ("A",), pair.handle((DictType(IntType(), TextType()),))) is None

    def test_a_rigid_variable_is_a_constant(self) -> None:
        show = TraitDef("Show", ENTRY_ID, (), 1, ("A",), (), None)
        rigid = show.handle((B,))
        assert match_head(show.handle((IntType(),)), (), rigid) is None
        assert match_head(show.handle((A,)), ("A",), rigid) == {"A": B}
        assert match_head(show.handle((B,)), (), rigid) == {}


class TestHeadCoversReceiver:
    def test_an_unknown_matches_anything_only_when_asked(self) -> None:
        show = TraitDef("Show", ENTRY_ID, (), 1, ("A",), (), None)
        head = show.handle((ArrayType(IntType()),))
        unknown = ArrayType(InferenceVarType())
        assert not head_covers_receiver(head, (), unknown)
        assert head_covers_receiver(head, (), unknown, unknowns=True)
        assert not head_covers_receiver(head, (), ArrayType(TextType()), unknowns=True)

    def test_a_repeated_parameter_agrees_up_to_unknowns(self) -> None:
        pair = TraitDef("Pair", ENTRY_ID, (), 1, ("A",), (), None)
        head = pair.handle((DictType(A, A),))
        for receiver, covered in (
            (DictType(ArrayType(InferenceVarType()), ArrayType(IntType())), True),
            (DictType(InferenceVarType(), IntType()), True),
            (DictType(ArrayType(IntType()), ArrayType(TextType())), False),
            (DictType(ArrayType(IntType()), IntType()), False),
        ):
            assert head_covers_receiver(head, ("A",), receiver, unknowns=True) is covered


class TestSolvingByInstance:
    def test_the_one_visible_matching_instance_solves_a_goal(self) -> None:
        table = TypeTable()
        show = _trait(table, "Show")
        instance = _instance(table, show, IntType())
        solved = solve_goal(show.handle((IntType(),)), table, NO_GIVENS, _visible(instance))
        assert solved == Solved(None, InstanceUse(instance, ()))

    def test_an_invisible_instance_does_not_count(self) -> None:
        table = TypeTable()
        show = _trait(table, "Show")
        _instance(table, show, IntType())
        result = solve_goal(show.handle((IntType(),)), table, NO_GIVENS)
        assert isinstance(result, Unsolved) and result.failure is GoalFailure.UNSATISFIED

    def test_several_matches_are_ambiguous_and_name_their_candidates(self) -> None:
        table = TypeTable()
        show = _trait(table, "Show")
        first = _instance(table, show, IntType())
        second = _instance(table, show, A, params=("A",), module=_OTHER)
        result = solve_goal(show.handle((IntType(),)), table, NO_GIVENS, _visible(first, second))
        assert isinstance(result, Unsolved)
        assert result.failure is GoalFailure.AMBIGUOUS
        assert result.candidates == (first, second)

    def test_a_context_goal_is_solved_recursively(self) -> None:
        table = TypeTable()
        show = _trait(table, "Show")
        base = _instance(table, show, IntType())
        wrapper = _instance(table, show, ArrayType(A), params=("A",), context=(show.handle((A,)),))
        goal = show.handle((ArrayType(ArrayType(IntType())),))
        solved = solve_goal(goal, table, NO_GIVENS, _visible(base, wrapper))
        assert isinstance(solved, Solved) and solved.instance is not None
        assert solved.instance.instance == wrapper
        ((inner_goal, inner),) = solved.instance.context
        assert inner_goal == show.handle((ArrayType(IntType()),))
        assert inner.instance is not None and inner.instance.instance == wrapper

    def test_a_failing_context_goal_reports_the_instances_on_the_way(self) -> None:
        table = TypeTable()
        show = _trait(table, "Show")
        wrapper = _instance(table, show, ArrayType(A), params=("A",), context=(show.handle((A,)),))
        result = solve_goal(
            show.handle((ArrayType(BoolType()),)), table, NO_GIVENS, _visible(wrapper)
        )
        assert isinstance(result, Unsolved)
        assert result.goal == show.handle((BoolType(),))
        assert result.via == (wrapper,)

    def test_a_given_wins_over_an_instance(self) -> None:
        table = TypeTable()
        show = _trait(table, "Show")
        instance = _instance(table, show, A, params=("A",))
        givens = givens_of([ConstraintSpec(show.handle((B,)))], table)
        solved = solve_goal(show.handle((B,)), table, givens, _visible(instance))
        assert isinstance(solved, Solved)
        assert solved.given is not None and solved.instance is None

    def test_a_rigid_variable_is_solved_only_by_a_general_instance(self) -> None:
        table = TypeTable()
        show = _trait(table, "Show")
        specific = _instance(table, show, IntType())
        result = solve_goal(show.handle((B,)), table, NO_GIVENS, _visible(specific))
        assert isinstance(result, Unsolved) and result.failure is GoalFailure.UNSATISFIED


def test_an_instance_solution_becomes_nested_instance_evidence() -> None:
    table = TypeTable()
    show = _trait(table, "Show")
    base = _instance(table, show, IntType())
    wrapper = _instance(table, show, ArrayType(A), params=("A",), context=(show.handle((A,)),))
    goal = show.handle((ArrayType(IntType()),))
    solved = solve_goal(goal, table, NO_GIVENS, _visible(base, wrapper))
    assert isinstance(solved, Solved)
    term = evidence_term(goal, solved, table, NO_GIVENS)
    assert term == InstanceEv(wrapper.decl_node_id, (InstanceEv(base.decl_node_id, ()),))
    assert set(instance_decls([term])) == {wrapper.decl_node_id, base.decl_node_id}
    assert instance_reads({7: (term,), 8: ()}) == {
        7: frozenset({wrapper.decl_node_id, base.decl_node_id})
    }


def test_diamond_contexts_share_solutions_and_evidence() -> None:
    table = TypeTable()
    p, q = _trait(table, "P"), _trait(table, "Q")
    context = (p.handle((A,)), q.handle((A,)))
    instances = [
        instance
        for trait in (p, q)
        for instance in (
            _instance(table, trait, IntType()),
            _instance(table, trait, ArrayType(A), params=("A",), context=context),
        )
    ]
    goal = p.handle((ArrayType(ArrayType(IntType())),))
    solved = solve_goal(goal, table, NO_GIVENS, _visible(*instances))
    assert isinstance(solved, Solved) and solved.instance is not None
    (_, left), (_, right) = solved.instance.context
    assert left.instance is not None and right.instance is not None
    assert all(
        a is b for (_, a), (_, b) in zip(left.instance.context, right.instance.context, strict=True)
    )

    term = evidence_term(goal, solved, table, NO_GIVENS)
    assert isinstance(term, InstanceEv)
    left_term, right_term = term.args
    assert isinstance(left_term, InstanceEv) and isinstance(right_term, InstanceEv)
    assert all(a is b for a, b in zip(left_term.args, right_term.args, strict=True))
    p_base, p_array, q_base, q_array = (instance.decl_node_id for instance in instances)
    assert list(instance_decls((term,))) == [p_array, p_array, p_base, q_base, q_array]
