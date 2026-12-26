"""Unit tests for one-way head matching and goal solving through instances."""

from __future__ import annotations

from collections.abc import Iterator
from itertools import count

import pytest

from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.modules.ids import ENTRY_ID, ModuleId
from agnette.agl.semantics import instances
from agnette.agl.semantics.evidence import (
    DecodableEv,
    DerivedEv,
    EvidenceBuilder,
    GivenEv,
    InstanceEv,
    instance_decls,
    instance_reads,
)
from agnette.agl.semantics.instances import (
    PatersonViolation,
    first_paterson_violation,
    head_covers_receiver,
    heads_equivalent,
    heads_overlap,
    match_head,
)
from agnette.agl.semantics.traits import (
    DERIVED,
    NO_GIVENS,
    ConstraintSpec,
    GoalFailure,
    InstanceUse,
    Solved,
    Unsolved,
    givens_of,
    matches_goal,
    solve_goal,
)
from agnette.agl.semantics.type_table import (
    InstanceDef,
    TraitBinding,
    TraitDef,
    TypeTable,
    create_seeded_type_table,
)
from agnette.agl.semantics.types import (
    AliasRef,
    ArrayType,
    BoolType,
    DictType,
    InferenceVarType,
    IntType,
    TextType,
    TraitType,
    Type,
    TypeVarType,
    same_identity,
    with_aliases,
)
from agnette.agl.typecheck.instances import applies_to_distinct_variables, head_home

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
    def test_the_one_matching_instance_solves_a_goal(self) -> None:
        table = TypeTable()
        show = _trait(table, "Show")
        instance = _instance(table, show, IntType())
        solved = solve_goal(show.handle((IntType(),)), table, NO_GIVENS)
        assert solved == Solved(None, InstanceUse(instance, ()))

    def test_several_matches_are_ambiguous_and_name_their_candidates(self) -> None:
        table = TypeTable()
        show = _trait(table, "Show")
        first = _instance(table, show, IntType())
        second = _instance(table, show, A, params=("A",), module=_OTHER)
        result = solve_goal(show.handle((IntType(),)), table, NO_GIVENS)
        assert isinstance(result, Unsolved)
        assert result.failure is GoalFailure.AMBIGUOUS
        assert result.candidates == (first, second)

    def test_incomparable_expansions_of_one_instance_are_ambiguous(self) -> None:
        table = TypeTable()
        pick = _trait(table, "Pick")
        x, y = TypeVarType("X"), TypeVarType("Y")

        def k(first: Type, second: Type) -> Type:
            return with_aliases(first, (_ref("Id", first, second), *first.aliases))

        a, b = _named("Name", TextType()), _named("Other", TextType())
        instance = InstanceDef(
            name="pick",
            module_id=ENTRY_ID,
            scope_path=(),
            decl_node_id=next(_IDS),
            type_params=("X", "Y"),
            context=(),
            head=pick.handle((k(x, y), y)),
            is_named=False,
            display_name="pick",
            is_block=True,
        )
        table.register_instance(instance)
        result = solve_goal(pick.handle((k(k(TextType(), a), b), a)), table, NO_GIVENS)
        assert isinstance(result, Unsolved)
        assert result.failure is GoalFailure.AMBIGUOUS

    def test_a_context_goal_is_solved_recursively(self) -> None:
        table = TypeTable()
        show = _trait(table, "Show")
        _instance(table, show, IntType())
        wrapper = _instance(table, show, ArrayType(A), params=("A",), context=(show.handle((A,)),))
        goal = show.handle((ArrayType(ArrayType(IntType())),))
        solved = solve_goal(goal, table, NO_GIVENS)
        assert isinstance(solved, Solved) and solved.instance is not None
        assert solved.instance.instance == wrapper
        ((inner_goal, inner),) = solved.instance.context
        assert inner_goal == show.handle((ArrayType(IntType()),))
        assert inner.instance is not None and inner.instance.instance == wrapper

    def test_a_failing_context_goal_reports_the_instances_on_the_way(self) -> None:
        table = TypeTable()
        show = _trait(table, "Show")
        wrapper = _instance(table, show, ArrayType(A), params=("A",), context=(show.handle((A,)),))
        result = solve_goal(show.handle((ArrayType(BoolType()),)), table, NO_GIVENS)
        assert isinstance(result, Unsolved)
        assert result.goal == show.handle((BoolType(),))
        assert result.via == (wrapper,)

    def test_a_given_wins_over_an_instance(self) -> None:
        table = TypeTable()
        show = _trait(table, "Show")
        _instance(table, show, A, params=("A",))
        givens = givens_of([ConstraintSpec(show.handle((B,)))], table)
        solved = solve_goal(show.handle((B,)), table, givens)
        assert isinstance(solved, Solved)
        assert solved.given is not None and solved.instance is None

    @pytest.mark.parametrize("copies", [1, 2])
    def test_only_the_least_expanded_givens_can_tie_an_instance(self, copies: int) -> None:
        table = TypeTable()
        trait = _trait(table, "Pick")
        _instance(table, trait, A, params=("A",))
        plain = trait.handle((TextType(),))
        named = trait.handle((_named("Name", TextType()),))
        givens = givens_of([ConstraintSpec(plain), *([ConstraintSpec(named)] * copies)], table)
        solved = solve_goal(named, table, givens)
        if copies == 1:
            assert isinstance(solved, Solved) and solved.given == givens.entries[1]
        else:
            assert isinstance(solved, Unsolved) and solved.failure is GoalFailure.AMBIGUOUS
            assert len(solved.constraints) == 2 and not solved.candidates

    def test_a_rigid_variable_is_solved_only_by_a_general_instance(self) -> None:
        table = TypeTable()
        show = _trait(table, "Show")
        _instance(table, show, IntType())
        result = solve_goal(show.handle((B,)), table, NO_GIVENS)
        assert isinstance(result, Unsolved) and result.failure is GoalFailure.UNSATISFIED


def test_an_instance_solution_becomes_nested_instance_evidence() -> None:
    table = TypeTable()
    show = _trait(table, "Show")
    base = _instance(table, show, IntType())
    wrapper = _instance(table, show, ArrayType(A), params=("A",), context=(show.handle((A,)),))
    goal = show.handle((ArrayType(IntType()),))
    solved = solve_goal(goal, table, NO_GIVENS)
    assert isinstance(solved, Solved)
    term = EvidenceBuilder(table, {}).term(goal, solved, NO_GIVENS)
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
    solved = solve_goal(goal, table, NO_GIVENS)
    assert isinstance(solved, Solved) and solved.instance is not None
    (_, left), (_, right) = solved.instance.context
    assert left.instance is not None and right.instance is not None
    assert all(
        a is b for (_, a), (_, b) in zip(left.instance.context, right.instance.context, strict=True)
    )

    term = EvidenceBuilder(table, {}).term(goal, solved, NO_GIVENS)
    assert isinstance(term, InstanceEv)
    left_term, right_term = term.args
    assert isinstance(left_term, InstanceEv) and isinstance(right_term, InstanceEv)
    assert all(a is b for a, b in zip(left_term.args, right_term.args, strict=True))
    p_base, p_array, q_base, q_array = (instance.decl_node_id for instance in instances)
    assert list(instance_decls((term,))) == [p_array, p_array, p_base, q_base, q_array]


def test_a_builtin_traits_home_is_the_module_declaring_it() -> None:
    table = create_seeded_type_table()
    equality = table.builtin_trait(BuiltinTrait.EQ, (IntType(),))
    assert head_home(equality, table) is None

    table.bind_builtin_trait(TraitBinding(next(_IDS), (_OTHER, (), "Eq"), BuiltinTrait.EQ))

    assert head_home(equality, table) == _OTHER


class TestDerivedLast:
    """A trait every type has: derivation answers only where no instance does."""

    def test_a_type_without_an_instance_is_derived(self) -> None:
        table = create_seeded_type_table()
        goal = table.builtin_trait(BuiltinTrait.SHOW, (ArrayType(IntType()),))
        assert solve_goal(goal, table, NO_GIVENS) == DERIVED

    def test_an_instance_whose_context_fails_is_not_derived(self) -> None:
        table = create_seeded_type_table()
        show = table.traits_by_id()[table.builtin_trait(BuiltinTrait.SHOW).decl_id]
        named = _trait(table, "Named")
        _instance(table, show, ArrayType(A), params=("A",), context=(named.handle((A,)),))

        solved = solve_goal(show.handle((ArrayType(IntType()),)), table, NO_GIVENS)

        assert isinstance(solved, Unsolved)


class TestWholeTypeHeads:
    """A builtin trait's instance is for every value of one declared type."""

    @staticmethod
    def _through_alias(*arguments: Type) -> Type:
        alias = AliasRef("Boxes", ENTRY_ID, (), 1, arguments)
        return with_aliases(ArrayType(ArrayType(IntType())), (alias,))

    def test_an_alias_answers_for_the_arguments_it_is_applied_to(self) -> None:
        assert applies_to_distinct_variables(self._through_alias())
        assert applies_to_distinct_variables(self._through_alias(A, B))
        assert not applies_to_distinct_variables(self._through_alias(A, A))
        assert not applies_to_distinct_variables(self._through_alias(IntType()))

    def test_an_aliased_variable_is_not_a_plain_one(self) -> None:
        aliased = with_aliases(A, (AliasRef("Id", ENTRY_ID, (), 2, (A,)),))
        assert not applies_to_distinct_variables(ArrayType(aliased))
        assert not applies_to_distinct_variables(self._through_alias(aliased))

    def test_without_an_alias_the_type_answers(self) -> None:
        assert applies_to_distinct_variables(DictType(A, B))
        assert applies_to_distinct_variables(TextType())
        assert not applies_to_distinct_variables(ArrayType(IntType()))
        assert not applies_to_distinct_variables(A)


def _ref(name: str, *args: Type) -> AliasRef:
    declarations = ("Id", "Name", "Other")
    return AliasRef(name, ENTRY_ID, (), 8000 + declarations.index(name), args)


def _id(argument: Type) -> Type:
    """*argument* reached through ``type Id[T] = T``."""
    return with_aliases(argument, (_ref("Id", argument), *argument.aliases))


def _named(name: str, argument: Type) -> Type:
    return with_aliases(argument, (_ref(name), *argument.aliases))


def _head(argument: Type) -> TraitType:
    return TraitType("Tr", (argument,))


@pytest.mark.parametrize("mode", ["exists", "ambiguous", "given", "partial-given", "wrapped"])
def test_independent_alias_choices_do_not_multiply(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = TypeTable()
    trait = _trait(table, "Pick")
    first = _named("Name", TextType())
    second = _named("Other", TextType())

    def tagged(carrier: Type, tag: Type) -> Type:
        return with_aliases(carrier, (_ref("Id", carrier, tag), *carrier.aliases))

    parameters: list[str] = []
    pattern: Type = TextType()
    actual: Type = TextType()
    expanded: Type = TextType()
    for i in range(10):
        x, y = TypeVarType(f"X{i}"), TypeVarType(f"Y{i}")
        parameters.extend((x.name, y.name))
        pattern = DictType(DictType(tagged(x, y), y), pattern)
        inner = tagged(TextType(), first)
        actual = DictType(DictType(tagged(inner, second), first), actual)
        expanded = DictType(DictType(inner, first), expanded)
    if mode == "wrapped":
        pattern = with_aliases(ArrayType(pattern), (_ref("Name", pattern),))
        actual = with_aliases(ArrayType(actual), (_ref("Name", actual),))
    elif mode == "partial-given":
        pattern, actual = DictType(first, pattern), DictType(first, actual)
        expanded = DictType(TextType(), expanded)
    instance = _instance(table, trait, pattern, params=tuple(parameters))
    goal = trait.handle((actual,))
    runs = instances._runs
    calls = 0

    def counted_runs(
        chain: tuple[AliasRef, ...], aliases: tuple[AliasRef, ...]
    ) -> Iterator[tuple[int, list[tuple[Type, Type]]]]:
        nonlocal calls
        calls += 1
        assert calls < 120, "independent matches were combined during search"
        return runs(chain, aliases)

    monkeypatch.setattr(instances, "_runs", counted_runs)
    if mode == "exists":
        assert matches_goal(goal, table, NO_GIVENS)
        assert head_covers_receiver(instance.head, instance.type_params, actual)
    elif mode == "given":
        givens = givens_of([ConstraintSpec(goal)], table)
        result = solve_goal(goal, table, givens)
        assert isinstance(result, Solved) and result.given is not None
    else:
        constraints = [ConstraintSpec(trait.handle((expanded,)))] if mode == "partial-given" else []
        result = solve_goal(goal, table, givens_of(constraints, table))
        assert isinstance(result, Unsolved) and result.failure is GoalFailure.AMBIGUOUS
        assert result.candidates == (instance,)
        assert not result.constraints
        assert len(result.instance_matches) == 2


def test_paterson_conditions_reject_non_decreasing_or_extra_variables() -> None:
    head = _head(DictType(A, IntType()))
    assert first_paterson_violation(head, ()) is None
    assert first_paterson_violation(head, (ConstraintSpec(_head(A)),)) is None
    assert first_paterson_violation(head, (ConstraintSpec(head),)) == PatersonViolation(0)
    assert first_paterson_violation(head, (ConstraintSpec(_head(B)),)) == PatersonViolation(0, "B")


def test_head_equivalence_requires_matching_in_both_directions() -> None:
    assert heads_equivalent(_head(A), ("A",), _head(B), ("B",))
    assert not heads_equivalent(_head(A), ("A",), _head(IntType()), ())
    assert not heads_equivalent(_head(IntType()), (), _head(A), ("A",))
    assert not heads_equivalent(TraitType("Tr", (A, B)), ("A", "B"), _head(A), ("A",))


def test_receiver_unknowns_respect_known_aliases() -> None:
    name = _named("Name", ArrayType(IntType()))
    other = _named("Other", ArrayType(InferenceVarType()))
    head = _head(name)
    assert head_covers_receiver(
        head, (), _named("Name", ArrayType(InferenceVarType())), unknowns=True
    )
    assert not head_covers_receiver(head, (), ArrayType(InferenceVarType()), unknowns=True)
    assert not head_covers_receiver(head, (), other, unknowns=True)
    assert head_covers_receiver(_head(A), ("A",), other, unknowns=True)
    assert not head_covers_receiver(
        _head(_id(A)), ("A",), ArrayType(InferenceVarType()), unknowns=True
    )
    assert head_covers_receiver(_head(_id(A)), ("A",), _id(ArrayType(IntType())), unknowns=True)


class TestAliasHeads:
    @pytest.mark.parametrize(
        ("left", "right", "overlapping"),
        [
            (_id(A), _id(B), True),
            (_id(A), IntType(), False),
            (_id(A), _id(IntType()), True),
            (A, _id(IntType()), True),
            (_id(A), _named("Other", IntType()), False),
            (_named("Name", IntType()), _named("Name", IntType()), True),
            (_named("Name", IntType()), _named("Other", IntType()), False),
            (ArrayType(_named("Name", IntType())), ArrayType(IntType()), False),
            (DictType(A, A), DictType(B, B), True),
            (DictType(A, A), DictType(B, _id(B)), False),
            (DictType(A, A), DictType(IntType(), _named("Name", IntType())), False),
        ],
    )
    def test_heads_overlap_only_with_matching_aliases(
        self, left: Type, right: Type, overlapping: bool
    ) -> None:
        assert heads_overlap(_head(left), _head(right)) is overlapping
        assert heads_overlap(_head(right), _head(left)) is overlapping

    def test_a_variable_written_through_an_alias_stands_for_what_is_behind_it(self) -> None:
        head = _head(_id(A))

        assert match_head(head, ("A",), _head(_id(IntType()))) == {"A": IntType()}
        assert match_head(head, ("A",), _head(_named("Name", _id(IntType())))) == {"A": IntType()}
        assert match_head(head, ("A",), _head(IntType())) is None

    @pytest.mark.parametrize("wrapped", [False, True])
    def test_matching_repeated_alias_runs_prefers_the_unexpanded_goal(self, wrapped: bool) -> None:
        goal = _id(_id(IntType()))
        if wrapped:
            goal = _named("Name", goal)
        bindings = match_head(_head(_id(A)), ("A",), _head(goal))
        assert bindings is not None and same_identity(bindings["A"], _id(IntType()))

    def test_alias_arguments_must_agree_with_later_repeated_variable_runs(self) -> None:
        pattern = with_aliases(B, (_ref("Id", B, A),))
        actual = with_aliases(IntType(), (_ref("Id", IntType(), TextType()),))
        head = TraitType("Tr", (pattern, _id(A)))
        goal = TraitType("Tr", (actual, _id(_id(IntType()))))
        assert match_head(head, ("A", "B"), goal) is None

    def test_alias_arguments_must_have_matching_constructors(self) -> None:
        pattern = with_aliases(IntType(), (_ref("Id", ArrayType(A)),))
        actual = with_aliases(IntType(), (_ref("Id", TextType()),))
        assert match_head(_head(pattern), ("A",), _head(actual)) is None

    def test_a_repeated_variable_stands_for_the_common_ancestor(self) -> None:
        head = _head(DictType(A, A))
        name = _named("Name", IntType())

        aliased = match_head(head, ("A",), _head(DictType(name, name)))
        mixed = match_head(head, ("A",), _head(DictType(name, IntType())))

        assert aliased is not None and same_identity(aliased["A"], name)
        assert mixed is not None and same_identity(mixed["A"], IntType())

    def test_matching_prefers_the_least_expanded_instantiated_head(self) -> None:
        def k(first: Type, second: Type) -> Type:
            return with_aliases(first, (_ref("Id", first, second), *first.aliases))

        x, y = TypeVarType("X"), TypeVarType("Y")
        r = _named("Name", TextType())
        outer = _named("Other", TextType())
        head = TraitType("Tr", (k(x, y), x, y))
        goal = TraitType("Tr", (k(k(TextType(), r), outer), TextType(), r))

        bindings = match_head(head, ("X", "Y"), goal)
        assert bindings is not None
        assert same_identity(bindings["Y"], r)

    def test_a_repeated_variable_takes_one_structure(self) -> None:
        head = _head(DictType(A, A))

        assert match_head(head, ("A",), _head(DictType(IntType(), TextType()))) is None
        # No run of the second occurrence agrees with the first.
        twice = _head(DictType(A, _id(A)))
        assert match_head(twice, ("A",), _head(DictType(TextType(), _id(_id(IntType()))))) is None

    def test_a_goal_never_gains_an_alias(self) -> None:
        name = _named("Name", IntType())

        assert match_head(_head(name), (), _head(IntType())) is None
        assert match_head(_head(name), (), _head(_named("Other", IntType()))) is None
        assert match_head(_head(IntType()), (), _head(name)) == {}
        assert not head_covers_receiver(_head(name), (), IntType())
        assert head_covers_receiver(_head(name), (), _named("Other", name))

    def test_fixed_mismatch_is_rejected_before_alias_run_combinations(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        parameters = tuple(f"T{i}" for i in range(12))
        patterns = tuple(_id(TypeVarType(name)) for name in parameters)
        actuals = tuple(_id(_id(IntType())) for _ in parameters)
        head = TraitType("Tr", (*patterns, _named("Name", IntType())))
        goal = TraitType("Tr", (*actuals, _named("Other", IntType())))
        runs = instances._runs
        calls = 0

        def counted_runs(
            chain: tuple[AliasRef, ...], aliases: tuple[AliasRef, ...]
        ) -> Iterator[tuple[int, list[tuple[Type, Type]]]]:
            nonlocal calls
            calls += 1
            assert calls < 100
            return runs(chain, aliases)

        monkeypatch.setattr(instances, "_runs", counted_runs)
        assert match_head(head, parameters, goal) is None

    def test_repeated_variable_mismatch_precedes_distinct_alias_run_choices(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        parameters = tuple(f"T{i}" for i in range(12))
        patterns = tuple(_id(TypeVarType(name)) for name in parameters)
        actuals = tuple(_id(_id(IntType())) for _ in parameters)
        head = TraitType("Tr", (*patterns, TypeVarType(parameters[0])))
        goal = TraitType("Tr", (*actuals, TextType()))
        runs = instances._runs
        calls = 0

        def counted_runs(
            chain: tuple[AliasRef, ...], aliases: tuple[AliasRef, ...]
        ) -> Iterator[tuple[int, list[tuple[Type, Type]]]]:
            nonlocal calls
            calls += 1
            assert calls < 200
            return runs(chain, aliases)

        monkeypatch.setattr(instances, "_runs", counted_runs)
        assert match_head(head, parameters, goal) is None

    def test_shared_repeated_variables_are_matched_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pattern: Type = _id(A)
        actual: Type = _id(IntType())
        for _ in range(12):
            pattern = DictType(pattern, pattern)
            actual = DictType(actual, actual)
        runs = instances._runs
        calls = 0

        def counted_runs(
            chain: tuple[AliasRef, ...], aliases: tuple[AliasRef, ...]
        ) -> Iterator[tuple[int, list[tuple[Type, Type]]]]:
            nonlocal calls
            calls += 1
            assert calls < 100
            return runs(chain, aliases)

        monkeypatch.setattr(instances, "_runs", counted_runs)
        assert match_head(_head(pattern), ("A",), _head(actual)) == {"A": IntType()}

    def test_fixed_precheck_preserves_expansion_and_alias_argument_bindings(self) -> None:
        pattern = with_aliases(IntType(), (_ref("Id", A),))
        actual = with_aliases(IntType(), (_ref("Id", IntType()),))
        head = TraitType("Tr", (pattern, IntType()))
        goal = TraitType("Tr", (actual, _named("Name", IntType())))
        assert match_head(head, ("A",), goal) == {"A": IntType()}

    def test_trait_types_in_arguments_are_exact(self) -> None:
        name = _named("Name", IntType())

        assert _head(name) != _head(IntType())
        assert _head(name) != IntType()
        assert match_head(_head(_head(IntType())), (), _head(_head(name))) is None
        pair = _head(DictType(_head(name), IntType()))
        assert match_head(_head(DictType(_head(A), A)), ("A",), pair) is None


def test_evidence_naming_a_type_is_distinguished_by_its_aliases() -> None:
    name = _named("Name", IntType())

    assert DecodableEv(name) == DecodableEv(name)
    assert hash(DecodableEv(name)) == hash(DecodableEv(name))
    assert DecodableEv(name) != DecodableEv(IntType())
    assert DerivedEv(name, trait=BuiltinTrait.SHOW) != DecodableEv(name)
    assert DecodableEv(name) != GivenEv(0)
