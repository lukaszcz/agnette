"""Tests for the AgL inference engine and inference-dependent checker behavior."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from agnette.agl.modules.ids import ModuleId
from agnette.agl.semantics.type_table import TypeDef, TypeTable
from agnette.agl.semantics.types import (
    ArrayType,
    BottomType,
    DictType,
    EnumType,
    FunctionType,
    InferenceVarType,
    IntType,
    RecordType,
    TextType,
    TraitType,
    Type,
    TypeVarType,
)
from agnette.agl.syntax.nodes import FuncDef
from agnette.agl.syntax.spans import SourceId, SourceSpan
from agnette.agl.typecheck.env import AglTypeError
from agnette.agl.typecheck.inference import (
    ConstraintOrigin,
    ConstraintRole,
    InferenceEngine,
    InferenceError,
)
from tests._agl_helpers import strip_decl_ids
from tests.agl.module_graph import resolve_and_check_inline_entry
from tests.agl.qualifier_support import span_text


def _span(line: int, source: str = "<test>") -> SourceSpan:
    return SourceSpan(line, 1, line, 2, line - 1, line, SourceId(source))


def _origin(
    engine: InferenceEngine,
    line: int,
    *,
    role: ConstraintRole = ConstraintRole.FUNCTION_ARGUMENT,
    subject: str = "id",
    type_param: str | None = "T",
) -> ConstraintOrigin:
    return engine.origin(_span(line), role=role, subject=subject, type_param=type_param)


def _nested_record_join(depth: int, field: str) -> str:
    """A program joining ``Name`` and ``Ref`` through *depth* records, each holding two of the last.

    Following every path to the innermost record, whose only field is of type *field*, would
    never end for a great *depth*.
    """
    records = "".join(
        f"record R{i}[T]\n  left: R{i - 1}[T]\n  right: R{i - 1}[T]\n" for i in range(1, depth + 1)
    )
    return (
        f"type Name = text\ntype Ref = text\nrecord R0[T]\n  field: {field}\n{records}"
        f"def give[T](nested: R{depth}[T], value: T) -> T = value\n"
        f"def probe(nested: R{depth}[Name], ref: Ref) -> text = give(nested, ref)\n"
    )


@pytest.mark.parametrize("depth", [0, 64])
def test_an_alias_held_in_nested_records_joins_a_sibling_alias(depth: int) -> None:
    checked = resolve_and_check_inline_entry(_nested_record_join(depth, "T"))

    [probe] = [
        item
        for item in checked.resolved.program.body.items
        if isinstance(item, FuncDef) and item.name == "probe"
    ]
    assert probe.body is not None
    assert repr(checked.node_types[probe.body.node_id]) == "text"


@pytest.mark.parametrize("depth", [0, 64])
def test_an_alias_taken_by_a_function_in_nested_records_rejects_a_sibling_alias(
    depth: int,
) -> None:
    source = _nested_record_join(depth, "T -> unit")

    with pytest.raises(AglTypeError) as caught:
        resolve_and_check_inline_entry(source)
    assert span_text(source, caught.value.span) == "nested"


def test_variance_recursive_polarities_reach_fixed_point() -> None:
    table = TypeTable()
    parameter = TypeVarType("T")
    recursive = RecordType("Loop", (parameter,), decl_id=1)
    table.register(
        TypeDef(
            kind="record",
            name="Loop",
            module_id=recursive.module_id,
            type_params=("T",),
            fields=(("value", parameter), ("next", FunctionType((recursive,), IntType()))),
            decl_node_id=1,
        )
    )
    engine = InferenceEngine(table)
    assert engine.takes(recursive, 0)
    assert not engine.contravariant(recursive, 0)


class TestInstantiation:
    def test_fresh_identity_and_ordered_independent_instantiations(self) -> None:
        engine = InferenceEngine()
        template = FunctionType(params=(TypeVarType("T"),), result=TypeVarType("T"))

        first = engine.instantiate(("T",), (template,))
        second = engine.instantiate(("T",), (template,))

        assert tuple(first.variables) == ("T",)
        assert first.variables["T"] != second.variables["T"]
        assert first.templates == (
            FunctionType(params=(first.variables["T"],), result=first.variables["T"]),
        )
        assert second.templates == (
            FunctionType(params=(second.variables["T"],), result=second.variables["T"]),
        )

    def test_instantiation_only_replaces_quantified_rigids(self) -> None:
        engine = InferenceEngine()
        instantiated = engine.instantiate(
            ("T",),
            (FunctionType((TypeVarType("T"), TypeVarType("U")), TypeVarType("T")),),
        )

        assert instantiated.templates == (
            FunctionType(
                (instantiated.variables["T"], TypeVarType("U")), instantiated.variables["T"]
            ),
        )

    def test_instantiation_freshens_every_supported_structural_constructor(self) -> None:
        engine = InferenceEngine()
        instantiated = engine.instantiate(
            ("T",),
            (
                ArrayType(TypeVarType("T")),
                DictType(TextType(), TypeVarType("T")),
                RecordType("Box", (TypeVarType("T"),)),
                EnumType("Option", (TypeVarType("T"),)),
                IntType(),
            ),
        )

        variable = instantiated.variables["T"]
        assert instantiated.templates == (
            ArrayType(variable),
            DictType(TextType(), variable),
            RecordType("Box", (variable,)),
            EnumType("Option", (variable,)),
            IntType(),
        )


class TestUnification:
    @pytest.mark.parametrize(
        ("left", "right"),
        [
            (IntType(), TextType()),
            (ArrayType(IntType()), ArrayType(TextType())),
            (DictType(TextType(), IntType()), DictType(TextType(), TextType())),
            (DictType(IntType(), IntType()), DictType(TextType(), IntType())),
            (FunctionType((IntType(),), IntType()), FunctionType((), IntType())),
            (TypeVarType("T"), TypeVarType("U")),
            (
                RecordType("Box", (IntType(),), ModuleId.from_path("one"), decl_id=1),
                RecordType("Box", (IntType(),), ModuleId.from_path("two"), decl_id=2),
            ),
            (RecordType("Box", (IntType(),)), EnumType("Box", (IntType(),))),
            (EnumType("Box", (IntType(),)), EnumType("Box", (IntType(), TextType()))),
            (EnumType("One", (IntType(),), decl_id=1), EnumType("Two", (IntType(),), decl_id=2)),
        ],
    )
    def test_shape_and_identity_mismatches_fail(self, left: Type, right: Type) -> None:
        engine = InferenceEngine()
        with pytest.raises(InferenceError):
            engine.unify(left, right, _origin(engine, 1))

    def test_unification_does_not_unify_two_same_named_declarations(self) -> None:
        # Two distinct declarations sharing one name path (a REPL
        # redeclaration mints a fresh identity for the same name, so the two
        # coexist) must never unify with each other, even though name and
        # module agree -- only ``decl_id`` distinguishes them.
        engine = InferenceEngine()
        old_box = RecordType("Box", (IntType(),), decl_id=1)
        new_box = RecordType("Box", (IntType(),), decl_id=2)

        with pytest.raises(InferenceError):
            engine.unify(old_box, new_box, _origin(engine, 1))

        old_option = EnumType("Option", (IntType(),), decl_id=1)
        new_option = EnumType("Option", (IntType(),), decl_id=2)

        with pytest.raises(InferenceError):
            engine.unify(old_option, new_option, _origin(engine, 2))

    def test_flexible_variables_merge_and_solve_to_a_rigid(self) -> None:
        engine = InferenceEngine()
        first = engine.fresh()
        second = engine.fresh()
        engine.unify(second, first, _origin(engine, 1))
        engine.unify(TypeVarType("T"), second, _origin(engine, 2))

        assert engine.zonk(first) == TypeVarType("T")
        assert engine.zonk(second) == TypeVarType("T")

    def test_structural_unification_descends_to_flexible_children(self) -> None:
        engine = InferenceEngine()
        array_variable = engine.fresh()
        dict_variable = engine.fresh()
        function_variable = engine.fresh()
        record_variable = engine.fresh()
        enum_variable = engine.fresh()

        engine.unify(ArrayType(array_variable), ArrayType(IntType()), _origin(engine, 1))
        engine.unify(
            DictType(TextType(), dict_variable),
            DictType(TextType(), TextType()),
            _origin(engine, 2),
        )
        engine.unify(
            FunctionType((function_variable,), function_variable),
            FunctionType((IntType(),), IntType()),
            _origin(engine, 3),
        )
        engine.unify(
            RecordType("Box", (record_variable,)),
            RecordType("Box", (IntType(),)),
            _origin(engine, 4),
        )
        engine.unify(
            EnumType("Option", (enum_variable,)),
            EnumType("Option", (TextType(),)),
            _origin(engine, 5),
        )

        assert tuple(engine.zonk(variable) for variable in (array_variable, function_variable)) == (
            IntType(),
            IntType(),
        )
        assert tuple(engine.zonk(variable) for variable in (dict_variable, enum_variable)) == (
            TextType(),
            TextType(),
        )
        assert engine.zonk(record_variable) == IntType()

    def test_structural_unification_descends_into_dict_key(self) -> None:
        # The key is a flexible child too, unified independently of the value.
        engine = InferenceEngine()
        key_variable = engine.fresh()

        engine.unify(
            DictType(key_variable, TextType()), DictType(IntType(), TextType()), _origin(engine, 1)
        )

        assert engine.zonk(key_variable) == IntType()

    def test_nominal_arguments_and_function_parts_are_invariant(self) -> None:
        engine = InferenceEngine()
        with pytest.raises(InferenceError):
            engine.unify(
                FunctionType((ArrayType(IntType()),), IntType()),
                FunctionType((ArrayType(TextType()),), IntType()),
                _origin(engine, 1),
            )
        with pytest.raises(InferenceError):
            engine.unify(
                RecordType("Box", (IntType(),)),
                RecordType("Box", (TextType(),)),
                _origin(engine, 2),
            )

    def test_member_record_unifies_only_with_a_rigid_enum_target(self) -> None:
        member = RecordType("Leaf", scope_path=("Tree",), decl_id=1)
        tree = EnumType("Tree", (IntType(),), decl_id=2)
        table = TypeTable()
        table.register(
            TypeDef(
                kind="enum",
                name="Tree",
                module_id=tree.module_id,
                type_params=("T",),
                members=(member,),
                decl_node_id=tree.decl_id,
            )
        )
        engine = InferenceEngine(table)

        engine.unify(member, tree, _origin(engine, 1))
        with pytest.raises(InferenceError):
            engine.unify(tree, member, _origin(engine, 2))
        with pytest.raises(InferenceError):
            engine.unify(
                RecordType("Other", scope_path=("Tree",), decl_id=3), tree, _origin(engine, 3)
            )
        with pytest.raises(InferenceError):
            engine.unify(ArrayType(member), ArrayType(tree), _origin(engine, 4))

    def test_member_record_unification_solves_captured_enum_arguments(self) -> None:
        table = TypeTable()
        tree = TypeDef(
            kind="enum",
            name="Tree",
            module_id=ModuleId.from_path("trees"),
            type_params=("T",),
            members=(RecordType("Leaf", (TypeVarType("T"),), scope_path=("Tree",), decl_id=1),),
            decl_node_id=2,
        )
        table.register(tree)
        engine = InferenceEngine(table)
        value_type = RecordType("Leaf", (engine.fresh(),), scope_path=("Tree",), decl_id=1)

        engine.unify(value_type, tree.handle((IntType(),)), _origin(engine, 1))

        assert engine.zonk(value_type.type_args[0]) == IntType()

    @pytest.mark.parametrize(
        "wrap",
        [
            lambda variable: ArrayType(variable),
            lambda variable: DictType(TextType(), variable),
            lambda variable: FunctionType((variable,), IntType()),
            lambda variable: RecordType("Box", (variable,)),
            lambda variable: EnumType("Option", (variable,)),
        ],
    )
    def test_occurs_check_rejects_each_structural_path(
        self, wrap: Callable[[InferenceVarType], Type]
    ) -> None:
        engine = InferenceEngine()
        variable = engine.fresh()

        with pytest.raises(InferenceError):
            engine.unify(variable, wrap(variable), _origin(engine, 1))

    def test_occurs_check_never_expands_nominal_definitions(self) -> None:
        engine = InferenceEngine()
        variable = engine.fresh()
        with pytest.raises(InferenceError):
            engine.unify(variable, RecordType("Recursive", (variable,)), _origin(engine, 1))

    def test_equal_flexible_variables_retain_evidence(self) -> None:
        """A self-unify doesn't erase prior evidence, but never outranks a real binding."""
        engine = InferenceEngine()
        variable = engine.fresh()
        touch = _origin(engine, 1)
        binding = _origin(engine, 2)
        engine.unify(variable, variable, touch)
        engine.unify(variable, IntType(), binding)

        with pytest.raises(InferenceError) as raised:
            engine.unify(variable, TextType(), _origin(engine, 3))
        assert raised.value.related[0][1] == _span(2)
        assert touch in raised.value.origins

    def test_bottom_succeeds_without_solving_a_flexible_variable(self) -> None:
        engine = InferenceEngine()
        variable = engine.fresh()
        engine.unify(variable, BottomType(), _origin(engine, 1))
        engine.unify(BottomType(), ArrayType(variable), _origin(engine, 2))

        assert engine.zonk(variable) == variable
        assert engine.is_solved(variable) is False


class TestContextCompletion:
    def test_context_fills_only_unresolved_representatives(self) -> None:
        engine = InferenceEngine()
        first = engine.fresh()
        second = engine.fresh()
        engine.complete_from_context(
            FunctionType((ArrayType(first),), DictType(TextType(), second)),
            FunctionType((ArrayType(IntType()),), DictType(TextType(), TextType())),
            _origin(engine, 1, role=ConstraintRole.EXPECTED_RESULT),
        )

        assert engine.zonk(first) == IntType()
        assert engine.zonk(second) == TextType()

    def test_trait_context_completes_arguments_of_the_same_declaration_only(self) -> None:
        engine = InferenceEngine()
        same = engine.fresh()
        other = engine.fresh()
        engine.complete_from_context(
            TraitType("Show", (same,), decl_id=1),
            TraitType("Show", (IntType(),), decl_id=1),
            _origin(engine, 1, role=ConstraintRole.EXPECTED_RESULT),
        )
        engine.complete_from_context(
            TraitType("Show", (other,), decl_id=1),
            TraitType("Show", (IntType(),), decl_id=2),
            _origin(engine, 2, role=ConstraintRole.EXPECTED_RESULT),
        )

        assert engine.zonk(same) == IntType()
        assert engine.is_solved(other) is False

    def test_trait_unification_binds_arguments_of_the_same_declaration_only(self) -> None:
        engine = InferenceEngine()
        variable = engine.fresh()
        engine.unify(
            TraitType("Show", (variable,), decl_id=1),
            TraitType("Show", (IntType(),), decl_id=1),
            _origin(engine, 1),
        )

        assert engine.zonk(variable) == IntType()
        with pytest.raises(InferenceError):
            engine.unify(
                TraitType("Show", (IntType(),), decl_id=1),
                TraitType("Show", (IntType(),), decl_id=2),
                _origin(engine, 2),
            )

    def test_member_record_context_completes_captured_enum_arguments(self) -> None:
        table = TypeTable()
        tree = TypeDef(
            kind="enum",
            name="Tree",
            module_id=ModuleId.from_path("trees"),
            type_params=("T",),
            members=(RecordType("Leaf", (TypeVarType("T"),), scope_path=("Tree",), decl_id=1),),
            decl_node_id=2,
        )
        table.register(tree)
        engine = InferenceEngine(table)
        value_type = RecordType("Leaf", (engine.fresh(),), scope_path=("Tree",), decl_id=1)

        engine.complete_from_context(value_type, tree.handle((IntType(),)), _origin(engine, 1))

        assert engine.zonk(value_type.type_args[0]) == IntType()
        engine.complete_from_context(
            RecordType("Other", scope_path=("Tree",), decl_id=3),
            tree.handle((IntType(),)),
            _origin(engine, 2),
        )

    def test_context_never_overrides_actual_equality_evidence(self) -> None:
        engine = InferenceEngine()
        variable = engine.fresh()
        engine.unify(variable, IntType(), _origin(engine, 1))
        engine.complete_from_context(variable, TextType(), _origin(engine, 2))

        assert engine.zonk(variable) == IntType()

    def test_context_ignores_mismatched_shapes_and_bottom(self) -> None:
        engine = InferenceEngine()
        variable = engine.fresh()
        engine.complete_from_context(
            ArrayType(variable), DictType(TextType(), IntType()), _origin(engine, 1)
        )
        engine.complete_from_context(variable, BottomType(), _origin(engine, 2))

        assert engine.is_solved(variable) is False

    def test_context_recurses_through_each_matching_shape(self) -> None:
        engine = InferenceEngine()
        array_variable = engine.fresh()
        dict_variable = engine.fresh()
        function_variable = engine.fresh()
        record_variable = engine.fresh()
        enum_variable = engine.fresh()
        engine.complete_from_context(
            ArrayType(array_variable), ArrayType(IntType()), _origin(engine, 1)
        )
        engine.complete_from_context(
            DictType(TextType(), dict_variable),
            DictType(TextType(), TextType()),
            _origin(engine, 2),
        )
        engine.complete_from_context(
            FunctionType((function_variable,), IntType()),
            FunctionType((TextType(),), IntType()),
            _origin(engine, 3),
        )
        engine.complete_from_context(
            RecordType("Box", (record_variable,)),
            RecordType("Box", (IntType(),)),
            _origin(engine, 4),
        )
        engine.complete_from_context(
            EnumType("Option", (enum_variable,)),
            EnumType("Option", (TextType(),)),
            _origin(engine, 5),
        )

        assert tuple(engine.zonk(variable) for variable in (array_variable, record_variable)) == (
            IntType(),
            IntType(),
        )
        assert tuple(
            engine.zonk(variable) for variable in (dict_variable, function_variable, enum_variable)
        ) == (TextType(), TextType(), TextType())

    def test_context_recurses_into_dict_key(self) -> None:
        # The key is completed from context independently of the value.
        engine = InferenceEngine()
        key_variable = engine.fresh()
        engine.complete_from_context(
            DictType(key_variable, TextType()), DictType(IntType(), TextType()), _origin(engine, 1)
        )

        assert engine.zonk(key_variable) == IntType()

    def test_context_ignores_recursive_or_incompatible_matching_shapes(self) -> None:
        engine = InferenceEngine()
        variable = engine.fresh()
        other = engine.fresh()
        engine.complete_from_context(variable, other, _origin(engine, 1))
        engine.complete_from_context(variable, variable, _origin(engine, 2))
        engine.complete_from_context(variable, ArrayType(variable), _origin(engine, 3))
        engine.complete_from_context(
            FunctionType((variable,), IntType()), FunctionType((), IntType()), _origin(engine, 4)
        )
        engine.complete_from_context(
            RecordType("Box", (variable,), decl_id=1),
            RecordType("Other", (IntType(),), decl_id=2),
            _origin(engine, 5),
        )
        engine.complete_from_context(
            EnumType("Option", (variable,)),
            EnumType(
                "Option",
                (),
            ),
            _origin(engine, 6),
        )
        engine.complete_from_context(
            EnumType("One", (engine.fresh(),), decl_id=1),
            EnumType("Two", (IntType(),), decl_id=2),
            _origin(engine, 7),
        )

        assert engine.is_solved(variable) is False
        assert engine.zonk(variable) == engine.zonk(other)


def test_mixed_provisional_literal_elements_report_a_type_error() -> None:
    source = "def id[T](value: T) -> T = value\nlet values = [id(?), id(1)]\nvalues"
    with pytest.raises(AglTypeError) as caught:
        resolve_and_check_inline_entry(source)
    assert span_text(source, caught.value.span) == "[id(?), id(1)]"


@pytest.mark.parametrize(
    ("expression", "offender"),
    (
        (
            "(if true => empty() else => Present(payload = 1)).payload",
            "if true => empty() else => Present(payload = 1)",
        ),
        ("[empty(), Present(payload = 1)]", "[empty(), Present(payload = 1)]"),
    ),
)
def test_common_type_does_not_narrow_a_provisional_enum_to_its_member(
    expression: str, offender: str
) -> None:
    source = (
        "enum Choice[T] = Absent | Present(payload: T)\n"
        "def empty[T]() -> Choice[T] = Absent\n"
        f"{expression}"
    )
    with pytest.raises(AglTypeError) as caught:
        resolve_and_check_inline_entry(source)
    assert span_text(source, caught.value.span) == offender


def test_method_with_inferred_return_uses_receiver_header_type() -> None:
    """Candidate inference retains the receiver's rigid generic slot in its body."""
    checked = resolve_and_check_inline_entry(
        "record Box[T]\n"
        "  value: T\n"
        "def Box::get[E](self) = self.value\n"
        "let box = Box(value = 1)\n"
        "Box::get(box)",
    )

    method = next(
        item
        for item in checked.resolved.program.body.items
        if isinstance(item, FuncDef) and item.name == "get"
    )
    signature = checked.type_env.get_function_signature_by_node_id(method.node_id)
    assert signature is not None
    assert signature.result == TypeVarType("E")
    assert strip_decl_ids(signature.params[0].type) == RecordType("Box", (TypeVarType("E"),))


def test_generic_call_widens_branches_to_a_partially_known_enum() -> None:
    checked = resolve_and_check_inline_entry(
        "enum Choice[T] = First | Second | Value(value: T)\n"
        "def extract[T](choice: Choice[T], fallback: T) -> T = fallback\n"
        "extract(if true => First | else => Second, 0)",
    )

    result = checked.resolved.program.body.items[-1]
    assert checked.node_types[result.node_id] == IntType()


def test_enum_branch_payload_infers_the_generic_argument_in_an_inferred_return() -> None:
    checked = resolve_and_check_inline_entry(
        "enum Choice[T] = Empty | Value(value: T)\n"
        "def wrap[T](choice: Choice[T]) -> Choice[T] = choice\n"
        "def choose() =\n"
        "  let saved = Value(value = 1)\n"
        "  wrap(if true => saved | else => Empty)\n"
        "choose()",
    )

    result = checked.resolved.program.body.items[-1]
    assert strip_decl_ids(checked.node_types[result.node_id]) == EnumType("Choice", (IntType(),))


def test_generic_lambda_widens_a_member_result_before_function_constraint() -> None:
    """A lambda result widens directly before its generic function slot is unified."""
    checked = resolve_and_check_inline_entry(
        "def apply[U](f: (int) -> Result[U, text]) -> Result[U, text] = f(1)\n"
        "apply(fn(value: int) => Result::Ok(value = value))",
    )

    result = checked.resolved.program.body.items[-1]
    result_type = checked.node_types[result.node_id]
    assert isinstance(result_type, EnumType)
    assert result_type.name == "Result"
    assert result_type.type_args == (IntType(), TextType())


def test_generic_lambda_widens_an_enum_result_before_function_constraint() -> None:
    """A lambda result widens before a generic nested function slot is unified."""
    checked = resolve_and_check_inline_entry(
        "enum Narrow[T]\n"
        "  | Some(value: T)\n"
        "  | None\n"
        "enum Wide[T] = Narrow::Some[T] | Narrow::None | Default\n"
        "def use[T](f: () -> Wide[T]) -> Wide[T] = f()\n"
        "let narrow: Narrow[int] = Narrow::Some(value = 1)\n"
        "use(fn() => narrow)",
    )

    result = checked.resolved.program.body.items[-1]
    result_type = checked.node_types[result.node_id]
    assert isinstance(result_type, EnumType)
    assert result_type.name == "Wide"
    assert result_type.type_args == (IntType(),)


def test_generic_lambda_rejects_a_member_result_that_conflicts_with_prior_evidence() -> None:
    """Direct member widening still reports conflicts from an earlier generic argument."""
    source = (
        "def apply[T](value: T, f: () -> Result[T, text]) -> Result[T, text] = f()\n"
        'apply("text", fn() => Result::Ok(value = 1))'
    )
    with pytest.raises(AglTypeError) as raised:
        resolve_and_check_inline_entry(source)

    span = raised.value.span
    assert span is not None
    assert source[span.start_offset : span.end_offset] == "Result::Ok(value = 1)"


def test_contextual_lambda_with_bottom_body_keeps_its_concrete_result_type() -> None:
    """A lambda which always raises still adopts its concrete function result context."""
    checked = resolve_and_check_inline_entry(
        "def apply(f: (int) -> Result[int, text]) -> Result[int, text] = f(1)\n"
        'apply(fn(value: int) => raise Abort(message = "failed"))',
    )

    result = checked.resolved.program.body.items[-1]
    result_type = checked.node_types[result.node_id]
    assert isinstance(result_type, EnumType)
    assert result_type.name == "Result"
    assert result_type.type_args == (IntType(), TextType())


def test_bound_generic_method_pins_receiver_and_inferrs_own_type_parameter() -> None:
    """Only method parameters beyond the receiver are inferred at member access."""
    checked = resolve_and_check_inline_entry(
        "record Box[T]\n"
        "  value: T\n"
        "def Box::map[T, U](self, f: (T) -> U) -> Box[U] = Box(value = f(self.value))\n"
        "let box = Box(value = 1)\n"
        'box.map(fn(value: int) -> text => "value")',
    )

    result = checked.resolved.program.body.items[-1]
    assert strip_decl_ids(checked.node_types[result.node_id]) == RecordType("Box", (TextType(),))


def test_bound_generic_method_accepts_explicit_own_type_parameter() -> None:
    """Explicit member instantiation supplies only parameters not pinned by the receiver."""
    checked = resolve_and_check_inline_entry(
        "record Box[T]\n"
        "  value: T\n"
        "def Box::map[T, U](self, f: (T) -> U) -> Box[U] = Box(value = f(self.value))\n"
        "let box = Box(value = 1)\n"
        'box.map::[text](fn(value: int) -> text => "value")',
    )

    result = checked.resolved.program.body.items[-1]
    assert strip_decl_ids(checked.node_types[result.node_id]) == RecordType("Box", (TextType(),))


def test_qualified_generic_member_infers_without_shadowing_a_bare_builtin() -> None:
    """A qualified generic function owns its spelling, while bare ``render`` stays builtin."""
    checked = resolve_and_check_inline_entry(
        "use Codec::*\n"
        "\n"
        "scope Codec\n"
        "  def render[T](value: T) -> array[T] = [value]\n"
        "end Codec\n"
        "\n"
        "let values = Codec::render(1)\n"
        "let text: text = render(1)\n"
        "values",
    )

    result = checked.resolved.program.body.items[-1]
    assert strip_decl_ids(checked.node_types[result.node_id]) == ArrayType(IntType())


class TestFinalizationAndProvenance:
    def test_solved_query_rejects_nested_unresolved_solution(self) -> None:
        engine = InferenceEngine()
        result = engine.fresh()
        element = engine.fresh()
        engine.unify(result, ArrayType(element), _origin(engine, 1))

        assert engine.is_solved(result) is False

        engine.unify(element, IntType(), _origin(engine, 2))

        assert engine.is_solved(result) is True

    def test_zonk_compresses_links_and_rebuilds_nested_types(self) -> None:
        engine = InferenceEngine()
        first = engine.fresh()
        second = engine.fresh()
        third = engine.fresh()
        engine.unify(first, second, _origin(engine, 1))
        engine.unify(second, third, _origin(engine, 2))
        engine.unify(third, IntType(), _origin(engine, 3))

        zonked = engine.zonk(FunctionType((first,), ArrayType(second)))

        assert zonked == FunctionType((IntType(),), ArrayType(IntType()))
        assert engine.zonk(first) == IntType()
        assert engine.zonk(third) == IntType()

    def test_requirements_and_leak_assertions_are_owned_and_reusable(self) -> None:
        engine = InferenceEngine()
        variable = engine.fresh()
        requirement = _origin(engine, 1, subject="id", type_param="T")
        engine.require_solved(variable, requirement)

        with pytest.raises(InferenceError) as raised:
            engine.check_requirements()
        assert raised.value.span == requirement.span
        assert "inference-var" not in str(raised.value)
        with pytest.raises(AssertionError):
            engine.assert_no_inference_vars((FunctionType((variable,), IntType()),))

        engine.unify(variable, IntType(), _origin(engine, 2))
        engine.check_requirements()
        engine.assert_no_inference_vars((FunctionType((variable,), IntType()),))

    @pytest.mark.parametrize("flagged", [False, True])
    def test_requirement_order_is_first_registration_whatever_the_evidence_flag(
        self, flagged: bool
    ) -> None:
        engine = InferenceEngine()
        first, second = engine.fresh(), engine.fresh()
        engine.require_solved(first, _origin(engine, 1))
        engine.require_solved(second, _origin(engine, 2))
        again = engine.origin(
            _span(3),
            role=ConstraintRole.FUNCTION_ARGUMENT,
            subject="id",
            type_param="T",
            evidence_entries=flagged,
        )
        engine.require_solved(first, again)

        with pytest.raises(InferenceError) as raised:
            engine.check_requirements()

        # Still the first variable reported; the flag only picks the origin shown.
        assert raised.value.span == _span(3 if flagged else 1)
        engine.unify(first, IntType(), _origin(engine, 4))
        with pytest.raises(InferenceError) as raised:
            engine.check_requirements()
        assert raised.value.span == _span(2)

    def test_requirement_rejects_a_solution_with_nested_unresolved_variables(self) -> None:
        engine = InferenceEngine()
        outer = engine.fresh()
        inner = engine.fresh()
        engine.unify(outer, ArrayType(inner), _origin(engine, 1))
        requirement = _origin(engine, 2, type_param="T")
        engine.require_solved(outer, requirement)

        with pytest.raises(InferenceError) as raised:
            engine.check_requirements()
        assert raised.value.span == requirement.span
        with pytest.raises(AssertionError):
            engine.assert_no_inference_vars((outer,))

    def test_mismatch_uses_failing_origin_and_earliest_related_evidence(self) -> None:
        engine = InferenceEngine()
        variable = engine.fresh()
        first = _origin(engine, 10, subject="id", type_param="T")
        second = _origin(engine, 20, subject="id", type_param="T")
        engine.unify(variable, IntType(), first)

        with pytest.raises(InferenceError) as raised:
            engine.unify(variable, TextType(), second)

        error = raised.value
        assert error.span == second.span
        assert error.origins == (first, second)
        [(note, span)] = error.related
        assert span == first.span
        assert "'id'" in note
        assert "inference-var" not in str(error)

    @pytest.mark.parametrize(
        ("role", "named", "quoted"),
        [
            (ConstraintRole.EXPECTED_RESULT, False, False),
            (ConstraintRole.LITERAL_ELEMENT, True, False),
            (ConstraintRole.EXPECTED_RESULT, True, True),
        ],
    )
    def test_a_related_note_quotes_only_a_named_subject(
        self, role: ConstraintRole, named: bool, quoted: bool
    ) -> None:
        engine = InferenceEngine()
        variable = engine.fresh()
        first = engine.origin(_span(1), role=role, subject="value", named=named)
        engine.unify(variable, IntType(), first)

        with pytest.raises(InferenceError) as raised:
            engine.unify(variable, TextType(), _origin(engine, 2))

        [(note, span)] = raised.value.related
        assert span == first.span
        assert raised.value.origins[0] == first
        assert ("'value'" in note) is quoted

    def test_conflict_related_note_prefers_a_binding_over_an_earlier_structural_merge(
        self,
    ) -> None:
        """An earlier variable-variable merge never outranks the later concrete binding."""
        engine = InferenceEngine()
        variable = engine.fresh()
        other = engine.fresh()
        merge = _origin(engine, 1, subject="merge", type_param="T")
        binding = _origin(engine, 2, subject="id", type_param="T")
        engine.unify(variable, other, merge)
        engine.unify(variable, IntType(), binding)

        with pytest.raises(InferenceError) as raised:
            engine.unify(variable, TextType(), _origin(engine, 3))

        assert raised.value.related[0][1] == binding.span

    def test_conflict_related_note_falls_back_to_the_earliest_touch_without_a_binding(
        self,
    ) -> None:
        """With no binding evidence at all, the related note cites the earliest touch."""
        engine = InferenceEngine()
        x = engine.fresh()
        y = engine.fresh()
        merge = _origin(engine, 1, subject="m", type_param="T")
        engine.unify(x, y, merge)

        with pytest.raises(InferenceError) as raised:
            engine.unify(ArrayType(x), TextType(), _origin(engine, 2, subject="o"))

        assert raised.value.related[0][1] == merge.span

    def test_conflict_related_note_cites_the_builtin_default_role(self) -> None:
        """A conflict against an applied builtin default cites the ``BUILTIN_DEFAULT`` role."""
        engine = InferenceEngine()
        variable = engine.fresh()
        default = _origin(engine, 1, role=ConstraintRole.BUILTIN_DEFAULT, subject="exec")
        engine.unify(variable, TextType(), default)

        with pytest.raises(InferenceError) as raised:
            engine.unify(variable, IntType(), _origin(engine, 2, subject="x"))

        assert raised.value.related[0][1] == default.span
        assert raised.value.origins[0].role is ConstraintRole.BUILTIN_DEFAULT

    def test_colliding_external_origin_sequences_keep_both_provenance_records(self) -> None:
        engine = InferenceEngine()
        variable = engine.fresh()
        first = ConstraintOrigin(_span(1), 0, ConstraintRole.FUNCTION_ARGUMENT, "first", "T")
        second = ConstraintOrigin(_span(2), 0, ConstraintRole.FUNCTION_ARGUMENT, "second", "T")
        engine.unify(variable, IntType(), first)

        with pytest.raises(InferenceError) as raised:
            engine.unify(variable, TextType(), second)

        assert raised.value.related[0][1] == first.span


def test_conflicting_constructor_fields_cite_the_fields_they_constrain() -> None:
    """A generic constructor's conflicting field arguments are attributed to their fields."""
    with pytest.raises(AglTypeError) as raised:
        resolve_and_check_inline_entry(
            'record Dup[T]\n  a: T\n  b: T\n\nlet d = Dup(a = 1, b = "s")'
        )

    cause = raised.value.__cause__
    assert isinstance(cause, InferenceError)
    origins = cause.origins
    assert [origin.subject for origin in origins] == ["a", "b"]
    assert {origin.role for origin in origins} == {ConstraintRole.CONSTRUCTOR_FIELD}


class TestWhenSolved:
    def test_candidate_mode_judges_a_solved_type_resolved(self) -> None:
        engine = InferenceEngine(candidate=True)
        variable = engine.fresh()
        engine.unify(variable, IntType(), _origin(engine, 1))

        judged = engine.when_solved([variable], lambda typ: typ, lambda: TextType())

        assert judged == IntType()

    def test_normal_mode_judges_an_unsolved_variable(self) -> None:
        engine = InferenceEngine()
        variable = engine.fresh()

        judged = engine.when_solved([variable], lambda typ: typ, lambda: TextType())

        assert judged == variable

    def test_candidate_mode_drops_the_judge_for_an_unsolved_head(self) -> None:
        engine = InferenceEngine(candidate=True)
        variable = engine.fresh()

        def judge(*_types: Type) -> Type:
            raise AssertionError("judge must not run")

        assert engine.when_solved([IntType(), variable], judge, lambda: TextType()) == TextType()

    def test_candidate_mode_drops_the_judge_for_a_head_with_unsolved_parts(self) -> None:
        engine = InferenceEngine(candidate=True)
        array = ArrayType(engine.fresh())

        assert engine.when_solved([array], lambda typ: typ, lambda: TextType()) == TextType()
