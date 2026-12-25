"""Descriptor templates: lowering, run-time composition, validation, evaluation."""

from __future__ import annotations

import pickle
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from agnette.agl import artifact_serialization
from agnette.agl.eval.ir_interpreter import IrInterpreter
from agnette.agl.ir.contracts import (
    ConversionFailureMode,
    DecodeSource,
    DictDecode,
    DictKeyForm,
    TypeDescriptor,
    TypeNodeKind,
)
from agnette.agl.ir.ids import DescriptorId, Location, NominalId, SourceId, SymbolId
from agnette.agl.ir.nodes import (
    IrBind,
    IrComposeDescriptor,
    IrConstText,
    IrDecode,
    IrExpr,
    IrTypeDescriptor,
)
from agnette.agl.ir.program import (
    DescriptorTables,
    ExecutableModule,
    ExecutableProgram,
    SourceFile,
    SymbolDescriptor,
)
from agnette.agl.ir.reserved_nominals import require_reserved_nominal_id
from agnette.agl.ir.type_terms import (
    AliasTerm,
    ArrayTerm,
    DescriptorTemplate,
    EnumShape,
    ExceptionShape,
    NominalDisplay,
    NominalFacts,
    NominalShape,
    NominalTerm,
    ParamTerm,
    RecordShape,
    ScalarKind,
    ScalarTerm,
    UnitTerm,
    render_term,
)
from agnette.agl.ir.validate import InvalidIrError, validate_ir
from agnette.agl.lower.descriptors import (
    DescriptorRegistry,
    merge_tables,
)
from agnette.agl.modules.ids import ENTRY_ID, ModuleId
from agnette.agl.runtime.descriptors import DescriptorComposer, NoWireFormError
from agnette.agl.semantics.exceptions import AglRaise
from agnette.agl.semantics.shapes import ShapeBuilder
from agnette.agl.semantics.type_table import AliasDef, TypeDef
from agnette.agl.semantics.types import (
    AliasRef,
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
    TraitType,
    Type,
    TypeVarType,
    UnitType,
    prepend_aliases,
    substitute,
)
from agnette.agl.semantics.values import ArrayValue, DictValue, IntValue, TextValue
from agnette.agl.type_derivation import (
    derive_descriptor,
    derive_finite_encode_plan,
    derive_schema_and_decode,
    derive_template_encode_plan,
    derive_type_tree,
)
from agnette.agl.type_schema import build_type_descriptor
from tests._agl_helpers import enum_typedef, next_decl_id, record_type, type_table_for
from tests.agl.ir_harness import evaluate_ir, evaluate_ir_with_externs, lower_modules

_T = TypeVarType("T")
_K = TypeVarType("K")
_V = TypeVarType("V")
_A = TypeVarType("A")
_B = TypeVarType("B")
_LOC = Location(source_id=SourceId(0), start_offset=0, end_offset=1, start_line=1, start_col=0)


# ---------------------------------------------------------------------------
# Fixture types
# ---------------------------------------------------------------------------


def _recursive(name: str, module_id: ModuleId = ENTRY_ID) -> tuple[RecordType, TypeDef]:
    """A generic ``name[T]`` with a ``T`` value and an array of itself."""
    decl = next_decl_id()
    handle = RecordType(name, type_args=(_T,), module_id=module_id, decl_id=decl)
    typedef = record_type(
        name,
        {"value": _T, "children": ArrayType(handle)},
        type_args=(_T,),
        type_params=("T",),
        module_id=module_id,
        decl_id=decl,
    )[1]
    return handle, typedef


_FOO, _FOO_DEF = record_type("Foo", {"n": IntType(), "label": TextType()})
_MODE_DEF = enum_typedef("Mode", {"Fast": {}, "Slow": {}})
_MODE = _MODE_DEF.handle()
_SHAPE_DEF = enum_typedef("Shape", {"Dot": {}, "Circle": {"radius": DecimalType()}})
_SHAPE = _SHAPE_DEF.handle()
_, _BOX_DEF = record_type(
    "Box", {"value": _T, "tags": ArrayType(TextType())}, type_params=("T",), type_args=(_T,)
)
_, _PAIR_DEF = record_type("Pair", {"first": _A, "second": _B}, type_params=("A", "B"))
_DOCUMENTED_DEF = replace(
    record_type("Documented", {"value": _T, "other": IntType()}, type_params=("T",))[1],
    doc="A documented record.",
    field_docs=(("value", "The value."),),
)
_, _TAG_DEF = record_type("Tag", {"name": TextType()}, type_params=("T",))
_CHOICE_DEF = enum_typedef("Choice", {"Nothing": {}, "Just": {"value": _T}}, type_params=("T",))
_TABLE_DEF = enum_typedef(
    "Table", {"Empty": {}, "Rows": {"rows": DictType(_K, _V)}}, type_params=("K", "V")
)
_TREE, _TREE_DEF = _recursive("Tree")
_OTHER_TREE, _OTHER_TREE_DEF = _recursive("Tree", ModuleId(("other",)))
_TABLE = type_table_for(
    _FOO_DEF,
    _MODE_DEF,
    _SHAPE_DEF,
    _BOX_DEF,
    _PAIR_DEF,
    _DOCUMENTED_DEF,
    _TAG_DEF,
    _CHOICE_DEF,
    _TABLE_DEF,
    _TREE_DEF,
    _OTHER_TREE_DEF,
)


def _nominal(typedef: TypeDef, *args: Type) -> Type:
    return typedef.handle(args)


def _compose(
    target: Type, args: Mapping[TypeVarType, Type]
) -> tuple[TypeDescriptor, TypeDescriptor]:
    """Return *target* composed from its leaves' descriptors, and its concrete descriptor.

    The composition runs over the tables lowering filled for the template and the arguments
    only, as it does in a program.
    """
    tables = DescriptorTables()
    registry = DescriptorRegistry(ShapeBuilder(_TABLE), DescriptorTables(), tables)
    evidence = {leaf: registry.operand(arg, {}, _LOC) for leaf, arg in args.items()}
    operand = registry.operand(target, evidence, _LOC)
    assert isinstance(operand, IrComposeDescriptor)
    composer = DescriptorComposer(dict(tables.templates), dict(tables.shapes))
    arguments = [_table_descriptor(tables, arg) for arg in operand.args]
    composed = composer.compose(operand.template_id, arguments)
    concrete = registry.operand(substitute(target, {k.name: v for k, v in args.items()}), {}, _LOC)
    return composed, _table_descriptor(tables, concrete)


def _table_descriptor(tables: DescriptorTables, operand: IrExpr) -> TypeDescriptor:
    assert isinstance(operand, IrTypeDescriptor)
    return tables.descriptors[operand.descriptor_id]


def _assert_composes(target: Type, args: Mapping[TypeVarType, Type]) -> TypeDescriptor:
    """Assert composition equals the concrete descriptor."""
    composed, concrete = _compose(target, args)
    assert composed == concrete
    return composed


_ARGS = [
    IntType(),
    TextType(),
    BoolType(),
    DecimalType(),
    JsonType(),
    _FOO,
    _MODE,
    _SHAPE,
    ArrayType(TextType()),
    DictType(TextType(), IntType()),
]


# ---------------------------------------------------------------------------
# Composition equals the concrete derivation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("arg", _ARGS)
def test_array(arg: Type) -> None:
    _assert_composes(ArrayType(_T), {_T: arg})


def test_nested_array_and_unit_free_dict_value() -> None:
    _assert_composes(ArrayType(ArrayType(_T)), {_T: _FOO})
    _assert_composes(DictType(TextType(), ArrayType(_V)), {_V: _FOO})


@pytest.mark.parametrize(
    ("key", "form"),
    [
        (TextType(), DictKeyForm.OBJECT_TEXT),
        (IntType(), DictKeyForm.OBJECT_STRINGIFIED),
        (BoolType(), DictKeyForm.OBJECT_STRINGIFIED),
        (_MODE, DictKeyForm.OBJECT_STRINGIFIED),
        (_FOO, DictKeyForm.ENTRIES),
        (_SHAPE, DictKeyForm.ENTRIES),
        (ArrayType(TextType()), DictKeyForm.ENTRIES),
    ],
)
def test_dict_key_forms(key: Type, form: DictKeyForm) -> None:
    for target, args in (
        (DictType(_K, IntType()), {_K: key}),
        (DictType(_K, _V), {_K: key, _V: _FOO}),
        (DictType(_K, ArrayType(_K)), {_K: key}),
        (DictType(ArrayType(_K), _V), {_K: key, _V: TextType()}),
    ):
        _assert_composes(target, args)
    composed = _assert_composes(DictType(_K, IntType()), {_K: key})
    assert composed.decode is not None
    assert isinstance(composed.decode.decode, DictDecode)
    assert composed.decode.decode.key_form is form


@pytest.mark.parametrize("arg", _ARGS)
def test_generic_record_and_enum(arg: Type) -> None:
    for typedef in (_BOX_DEF, _CHOICE_DEF, _DOCUMENTED_DEF, _TREE_DEF):
        _assert_composes(_nominal(typedef, _T), {_T: arg})
    _assert_composes(_nominal(_TAG_DEF, _T), {_T: arg})


@pytest.mark.parametrize(
    "phantom",
    [
        _T,
        FunctionType((_T,), IntType()),
        FunctionType((FunctionType((_T, _FOO), _T),), TextType()),
        TraitType("Show", (_T, _FOO), module_id=ModuleId(("lib",)), decl_id=next_decl_id()),
    ],
)
def test_phantom_argument_keeps_the_instantiation_label(phantom: Type) -> None:
    target = _nominal(_TAG_DEF, phantom)
    args = {_T: TextType()}
    composed = _assert_composes(target, args)
    assert composed.label == repr(substitute(target, {"T": TextType()}))

    compose, tables = _registered(target, args)
    with pytest.raises(AglRaise) as raised:
        _run((IrBind(_LOC, SymbolId(0), _decode(compose, "not a Tag")),), tables)
    assert raised.value.exc.nominal == NominalId(require_reserved_nominal_id("CastError"))
    assert raised.value.exc.fields["target-type"] == TextValue(composed.label)


def test_phantom_alias_cast_uses_instantiated_display_and_int_wire_type() -> None:
    bindings = evaluate_ir(
        "type Tag[T] = int\n"
        "def convert[T](j: json) -> Tag[T] = j as Tag[T]\n"
        "let good = convert::[bool](42 as json)\n"
        "let bad = try\n"
        '  let _ = convert::[bool]("bad" as json)\n'
        '  "unexpected"\n'
        "catch CastError as e => e.target-type\n"
        "()"
    )
    assert bindings["good"] == IntValue(42)
    assert bindings["bad"] == TextValue("Tag[bool]")


def test_alias_display_only_evidence_accepts_non_wire_types() -> None:
    bindings = evaluate_ir(
        "type Tag[A, B] = array[A]\n"
        "def convert[A, B]{Decodable[A]}(j: json) -> Tag[A, B] = j as Tag[A, B]\n"
        "def forward[B](j: json) -> Tag[int, B] = convert::[int, B](j)\n"
        "let bad = try\n"
        '  let _ = forward::[int -> text]("bad" as json)\n'
        '  "unexpected"\n'
        "catch CastError as e => e.target-type\n"
        "()"
    )
    assert bindings["bad"] == TextValue("Tag[int, int -> text]")


def test_phantom_alias_text_cast_uses_instantiated_display() -> None:
    bindings = evaluate_ir(
        "type Tag[T] = int\n"
        "def convert[T](s: text) -> Tag[T] = s as Tag[T]\n"
        "let bad = try\n"
        '  let _ = convert::[bool]("bad")\n'
        '  "unexpected"\n'
        "catch CastError as e => e.target-type\n"
        "()"
    )
    assert bindings["bad"] == TextValue("Tag[bool]")


def test_companion_contract_spells_the_instantiated_phantom_type(tmp_path: Path) -> None:
    bindings, _ = evaluate_ir_with_externs(
        "record Tag[A]\n  name: text\n"
        "trait Show[A]\n  def show(x: A) -> text\n"
        "extern def label[A]{Decodable[A]}() -> text\n"
        "def generic[T]{Decodable[T]}() -> text = label::[Tag[(Show[T]) -> int]]()\n"
        "let composed = generic::[text]()\n"
        "let concrete = label::[Tag[(Show[text]) -> int]]()\n"
        "()",
        "def label(contract):\n    return contract.label\n",
        tmp_path,
    )
    assert bindings["composed"] == bindings["concrete"] == TextValue("Tag[Show[text] -> int]")


@pytest.mark.parametrize(("key", "value"), [(TextType(), IntType()), (_MODE, _FOO), (_FOO, _MODE)])
def test_param_keyed_dict_inside_enum_variant(key: Type, value: Type) -> None:
    _assert_composes(_nominal(_TABLE_DEF, _K, _V), {_K: key, _V: value})
    _assert_composes(_nominal(_TABLE_DEF, _K, ArrayType(_K)), {_K: key})


@pytest.mark.parametrize("arg", [IntType(), _FOO, ArrayType(_MODE)])
def test_repeated_and_nested_parameters(arg: Type) -> None:
    pair = _PAIR_DEF
    _assert_composes(_nominal(pair, _T, _T), {_T: arg})
    _assert_composes(_nominal(pair, _nominal(pair, _T, _T), _T), {_T: arg})
    _assert_composes(_nominal(pair, _A, _B), {_A: arg, _B: _FOO})


@pytest.mark.parametrize("arg", [IntType(), TextType(), _FOO])
def test_shared_instantiations_are_hoisted_like_concrete_ones(arg: Type) -> None:
    tree_t = _nominal(_TREE_DEF, _T)
    target = _nominal(_PAIR_DEF, tree_t, _nominal(_TREE_DEF, IntType()))
    _assert_composes(target, {_T: arg})
    _assert_composes(_nominal(_PAIR_DEF, tree_t, tree_t), {_T: arg})


def test_same_named_declarations_of_different_modules_get_distinct_keys() -> None:
    target = _nominal(_PAIR_DEF, _nominal(_TREE_DEF, _T), _nominal(_OTHER_TREE_DEF, _T))
    composed = _assert_composes(target, {_T: IntType()})
    assert composed.decode is not None
    keys = [key for key, _ in composed.decode.defs]
    assert len(keys) == len(set(keys)) == 2


def test_composition_of_composed_arguments() -> None:
    arrays = ArrayType(_T)
    _assert_composes(DictType(TextType(), arrays), {_T: _FOO})
    _assert_composes(_nominal(_BOX_DEF, ArrayType(_nominal(_CHOICE_DEF, _T))), {_T: _MODE})


def test_unit_is_the_descriptor_of_a_bare_unit_leaf_only() -> None:
    unit = build_type_descriptor(UnitType(), ShapeBuilder(_TABLE))
    assert unit.term == UnitTerm()
    assert unit.decode is None
    assert derive_type_tree(unit.term, {}).root.kind is TypeNodeKind.UNIT


# ---------------------------------------------------------------------------
# Non-wire instantiations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "target", [ArrayType(_T), DictType(TextType(), _T), _nominal(_BOX_DEF, _T)]
)
def test_composition_at_unit_has_no_wire_form(target: Type) -> None:
    tables = DescriptorTables()
    registry = DescriptorRegistry(ShapeBuilder(_TABLE), DescriptorTables(), tables)
    evidence = {_T: registry.operand(UnitType(), {}, _LOC)}
    operand = registry.operand(target, evidence, _LOC)
    assert isinstance(operand, IrComposeDescriptor)
    composer = DescriptorComposer(tables.templates, tables.shapes)
    with pytest.raises(NoWireFormError):
        composer.compose(operand.template_id, [_table_descriptor(tables, evidence[_T])])


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def test_registry_operand_kinds() -> None:
    link, module = DescriptorTables(), DescriptorTables()
    registry = DescriptorRegistry(ShapeBuilder(_TABLE), link, module)
    closed = registry.operand(ArrayType(IntType()), {}, _LOC)
    assert isinstance(closed, IrTypeDescriptor)
    assert module.descriptors[closed.descriptor_id].label == "array[int]"

    evidence = registry.operand(IntType(), {}, _LOC)
    assert registry.operand(_T, {_T: evidence}, _LOC) is evidence

    composed = registry.operand(DictType(_K, ArrayType(_V)), {_K: evidence, _V: closed}, _LOC)
    assert isinstance(composed, IrComposeDescriptor)
    assert composed.args == (evidence, closed)
    assert module.templates[composed.template_id].arity == 2
    assert link.templates == module.templates and link.shapes == module.shapes


def test_registry_registers_each_entry_once_and_templates_ignore_variable_names() -> None:
    link, module = DescriptorTables(), DescriptorTables()
    registry = DescriptorRegistry(ShapeBuilder(_TABLE), link, module)
    arg = registry.operand(IntType(), {}, _LOC)
    first = registry.operand(DictType(_K, _V), {_K: arg, _V: arg}, _LOC)
    renamed = registry.operand(DictType(_A, _B), {_A: arg, _B: arg}, _LOC)
    again = registry.operand(DictType(_K, _V), {_K: arg, _V: arg}, _LOC)
    assert isinstance(first, IrComposeDescriptor)
    assert isinstance(renamed, IrComposeDescriptor)
    assert isinstance(again, IrComposeDescriptor)
    assert first.template_id == renamed.template_id == again.template_id
    assert len(module.templates) == 1
    assert registry.operand(IntType(), {}, _LOC) == arg
    assert len(module.descriptors) == 1


def test_registry_distinguishes_repeated_from_distinct_leaves() -> None:
    registry = DescriptorRegistry(ShapeBuilder(_TABLE), DescriptorTables(), DescriptorTables())
    arg = registry.operand(IntType(), {}, _LOC)
    repeated = registry.operand(DictType(_K, _K), {_K: arg}, _LOC)
    distinct = registry.operand(DictType(_K, _V), {_K: arg, _V: arg}, _LOC)
    assert isinstance(repeated, IrComposeDescriptor)
    assert isinstance(distinct, IrComposeDescriptor)
    assert repeated.template_id != distinct.template_id
    assert len(repeated.args) == 1 and len(distinct.args) == 2


def test_module_tables_carry_the_shapes_they_need_after_an_earlier_module() -> None:
    link = DescriptorTables()
    DescriptorRegistry(ShapeBuilder(_TABLE), link, DescriptorTables()).operand(_FOO, {}, _LOC)
    later = DescriptorTables()
    DescriptorRegistry(ShapeBuilder(_TABLE), link, later).operand(ArrayType(_FOO), {}, _LOC)
    assert set(later.shapes) == set(link.shapes) != set()


def test_self_validation_compares_a_linked_entry_with_its_derivation() -> None:
    link = DescriptorTables()
    DescriptorRegistry(ShapeBuilder(_TABLE), link, DescriptorTables()).operand(IntType(), {}, _LOC)
    (key, entry) = next(iter(link.descriptors.items()))
    link.descriptors[key] = replace(entry, label="other")
    with pytest.raises(InvalidIrError):
        DescriptorRegistry(ShapeBuilder(_TABLE), link, DescriptorTables()).operand(
            IntType(), {}, _LOC
        )


def test_merge_keeps_the_first_entry_and_rejects_conflicts() -> None:
    first = DescriptorTables()
    DescriptorRegistry(ShapeBuilder(_TABLE), DescriptorTables(), first).operand(_FOO, {}, _LOC)
    copy = first.copy()
    merged = first.copy()
    merge_tables(merged, copy)
    assert all(merged.shapes[k] is v for k, v in first.shapes.items())
    shape = next(iter(first.shapes.values()))
    key = next(iter(first.shapes))
    conflicting = DescriptorTables(shapes={key: replace(shape, doc="other")})
    with pytest.raises(InvalidIrError):
        merge_tables(merged, conflicting)


def test_tables_round_trip_through_artifact_serialization() -> None:
    tables = DescriptorTables()
    registry = DescriptorRegistry(ShapeBuilder(_TABLE), DescriptorTables(), tables)
    arg = registry.operand(_nominal(_TREE_DEF, IntType()), {}, _LOC)
    registry.operand(_nominal(_PAIR_DEF, _A, _B), {_A: arg, _B: arg}, _LOC)
    key = b"descriptor-tables-round-trip"
    artifact_serialization.save(key, "descriptor-tables-test", tables)
    restored = artifact_serialization.load(key, "descriptor-tables-test")
    assert restored == tables


# ---------------------------------------------------------------------------
# Lowering: shapes travel with the program
# ---------------------------------------------------------------------------

_AGENT = 'let impl = AgentCommand("impl")\n'


def test_independently_lowered_modules_share_descriptors_and_shapes(tmp_path: Path) -> None:
    library = (
        "record Item\n  n: int\n  label: text\n\n"
        'def from-lib() -> array[Item] = ask("p", agent = AgentCommand("impl"))\n'
    )
    entry = (
        "import lib\n"
        + _AGENT
        + 'let a: array[lib::Item] = ask("p", agent = impl)\n'
        + 'let b: dict[text, lib::Item] = ask("p", agent = impl)\n'
        + "lib::from-lib()"
    )
    program = lower_modules(entry, {"lib": library}, tmp_path)
    validate_ir(program, deep=True)
    labels = sorted(d.label for d in program.type_descriptors.values())
    assert len(labels) == len(set(labels))
    nominals = {
        node.nominal for d in program.type_descriptors.values() for node in _nominal_terms(d.term)
    }
    assert nominals and nominals <= set(program.nominal_shapes)
    assert not program.descriptor_templates


def _nominal_terms(term: object) -> list[NominalTerm]:
    if isinstance(term, NominalTerm):
        return [term, *(n for arg in term.args for n in _nominal_terms(arg))]
    if isinstance(term, ArrayTerm):
        return _nominal_terms(term.elem)
    inner = [getattr(term, "key", None), getattr(term, "value", None)]
    return [n for part in inner if part is not None for n in _nominal_terms(part)]


# ---------------------------------------------------------------------------
# IR validation and evaluation
# ---------------------------------------------------------------------------


def _text(value: str) -> IrConstText:
    return IrConstText(location=_LOC, value=value)


def _decode(descriptor: IrExpr, document: str) -> IrDecode:
    return IrDecode(
        location=_LOC,
        value=_text(document),
        descriptor=descriptor,
        source=DecodeSource.TEXT,
        source_label="text",
        failure_mode=ConversionFailureMode.RAISE_CAST_ERROR,
    )


def _program(initializers: tuple[IrExpr, ...], tables: DescriptorTables) -> ExecutableProgram:
    return ExecutableProgram(
        entry_module=ENTRY_ID,
        modules={ENTRY_ID: ExecutableModule(module_id=ENTRY_ID, initializers=initializers)},
        symbols={
            SymbolId(i): SymbolDescriptor(SymbolId(i), False, f"result{i}", ENTRY_ID)
            for i in range(len(initializers))
        },
        nominals={},
        sources={SourceId(0): SourceFile(display_name="<test>", normalized_text="test")},
        type_descriptors=dict(tables.descriptors),
        descriptor_templates=dict(tables.templates),
        nominal_shapes=dict(tables.shapes),
        nominal_facts=dict.fromkeys(tables.shapes, NominalFacts(True, True, True, ())),
    )


def _registered(
    target: Type, args: Mapping[TypeVarType, Type]
) -> tuple[IrComposeDescriptor, DescriptorTables]:
    tables = DescriptorTables()
    registry = DescriptorRegistry(ShapeBuilder(_TABLE), DescriptorTables(), tables)
    evidence = {leaf: registry.operand(arg, {}, _LOC) for leaf, arg in args.items()}
    operand = registry.operand(target, evidence, _LOC)
    assert isinstance(operand, IrComposeDescriptor)
    return operand, tables


def _run(initializers: tuple[IrExpr, ...], tables: DescriptorTables) -> dict[str, object]:
    program = _program(initializers, tables)
    validate_ir(program, deep=True)
    return dict(IrInterpreter(program).run())


def test_composed_descriptor_decodes_at_runtime() -> None:
    compose, tables = _registered(DictType(TextType(), ArrayType(_V)), {_V: IntType()})
    result = _run((IrBind(_LOC, SymbolId(0), _decode(compose, '{"a": [1, 2]}')),), tables)
    assert result["result0"] == DictValue({"a": ArrayValue([IntValue(1), IntValue(2)])})


def test_a_composition_is_an_argument_of_another() -> None:
    inner, tables = _registered(ArrayType(_T), {_T: IntType()})
    registry = DescriptorRegistry(ShapeBuilder(_TABLE), DescriptorTables(), tables)
    outer = registry.operand(DictType(TextType(), _V), {_V: inner}, _LOC)
    result = _run((IrBind(_LOC, SymbolId(0), _decode(outer, '{"k": [1]}')),), tables)
    assert result["result0"] == DictValue({"k": ArrayValue([IntValue(1)])})


def test_a_composition_is_derived_once_per_run() -> None:
    compose, tables = _registered(ArrayType(_T), {_T: ArrayType(IntType())})
    composer = DescriptorComposer(tables.templates, tables.shapes)
    arguments = [_table_descriptor(tables, arg) for arg in compose.args]
    first = composer.compose(compose.template_id, arguments)
    assert composer.compose(compose.template_id, arguments) is first


def test_composition_across_modules_equals_the_concrete_descriptor() -> None:
    template_module, argument_module = DescriptorTables(), DescriptorTables()
    template_registry = DescriptorRegistry(
        ShapeBuilder(type_table_for(_BOX_DEF)), DescriptorTables(), template_module
    )
    argument_registry = DescriptorRegistry(
        ShapeBuilder(type_table_for(_FOO_DEF)), DescriptorTables(), argument_module
    )
    compose = template_registry.operand(
        _nominal(_BOX_DEF, _T), {_T: argument_registry.operand(_FOO, {}, _LOC)}, _LOC
    )
    assert isinstance(compose, IrComposeDescriptor)
    linked = DescriptorTables()
    merge_tables(linked, template_module)
    merge_tables(linked, argument_module)
    composer = DescriptorComposer(linked.templates, linked.shapes)
    composed = composer.compose(
        compose.template_id, [_table_descriptor(argument_module, arg) for arg in compose.args]
    )
    assert composed == build_type_descriptor(_nominal(_BOX_DEF, _FOO), ShapeBuilder(_TABLE))


def test_a_composition_without_wire_form_raises_a_type_error() -> None:
    tables = DescriptorTables()
    registry = DescriptorRegistry(ShapeBuilder(_TABLE), DescriptorTables(), tables)
    unit = registry.operand(UnitType(), {}, _LOC)
    compose = registry.operand(ArrayType(_T), {_T: unit}, _LOC)
    program = _program((IrBind(_LOC, SymbolId(0), _decode(compose, "[]")),), tables)
    with pytest.raises(AglRaise) as raised:
        IrInterpreter(program).run()
    assert raised.value.exc.nominal == NominalId(require_reserved_nominal_id("TypeError"))


def _validates(compose: IrComposeDescriptor, tables: DescriptorTables) -> None:
    validate_ir(_program((IrBind(_LOC, SymbolId(0), _decode(compose, "[]")),), tables), deep=True)


def _array_template() -> tuple[IrComposeDescriptor, DescriptorTables]:
    compose, tables = _registered(ArrayType(_T), {_T: IntType()})
    _validates(compose, tables)
    return compose, tables


def test_validation_rejects_a_composition_of_an_unregistered_template() -> None:
    compose, tables = _array_template()
    with pytest.raises(InvalidIrError):
        _validates(replace(compose, template_id=DescriptorId("missing")), tables)


def test_validation_rejects_a_composition_with_the_wrong_argument_count() -> None:
    compose, tables = _array_template()
    for args in ((), compose.args * 2):
        with pytest.raises(InvalidIrError):
            _validates(replace(compose, args=args), tables)


def test_validation_walks_the_composition_arguments() -> None:
    compose, tables = _array_template()
    broken = replace(compose, args=(IrTypeDescriptor(_LOC, DescriptorId("missing")),))
    with pytest.raises(InvalidIrError):
        _validates(broken, tables)


def test_validation_rejects_malformed_templates() -> None:
    compose, tables = _array_template()
    leaf = ParamTerm(0)
    for template in (
        DescriptorTemplate(ArrayTerm(ParamTerm(1)), ArrayTerm(ParamTerm(1))),
        DescriptorTemplate(ArrayTerm(leaf), ArrayTerm(ParamTerm(1))),
        DescriptorTemplate(
            ArrayTerm(ScalarTerm(ScalarKind.INT)), ArrayTerm(ScalarTerm(ScalarKind.INT))
        ),
        DescriptorTemplate(
            ArrayTerm(leaf), ArrayTerm(AliasTerm("A", (ParamTerm(1),), ParamTerm(0)))
        ),
        DescriptorTemplate(ArrayTerm(AliasTerm("A", (leaf,), ParamTerm(0))), ArrayTerm(leaf)),
        DescriptorTemplate(leaf, leaf),
    ):
        tables.templates[compose.template_id] = template
        with pytest.raises(InvalidIrError):
            _validates(compose, tables)


def test_validation_rejects_terms_without_shapes_or_with_wrong_arity() -> None:
    compose, tables = _registered(_nominal(_BOX_DEF, _T), {_T: IntType()})
    _validates(compose, tables)
    template = tables.templates[compose.template_id]
    assert isinstance(template.term, NominalTerm)
    nominal = template.term.nominal
    without = DescriptorTables(
        tables.descriptors,
        tables.templates,
        {k: v for k, v in tables.shapes.items() if k != nominal},
    )
    with pytest.raises(InvalidIrError):
        _validates(compose, without)
    wrong = dict(tables.templates)
    wrong[compose.template_id] = DescriptorTemplate(
        NominalTerm(nominal, (ParamTerm(0),) * 2), ParamTerm(0)
    )
    with pytest.raises(InvalidIrError):
        _validates(compose, replace(tables, templates=wrong))


def test_validation_rejects_an_enum_member_without_a_record_shape() -> None:
    compose, tables = _registered(_nominal(_CHOICE_DEF, _T), {_T: IntType()})
    _validates(compose, tables)
    enum = next(v for v in tables.shapes.values() if isinstance(v, EnumShape))
    members = {member.nominal for member in enum.members}
    shapes = {k: v for k, v in tables.shapes.items() if k not in members}
    assert members and enum in shapes.values()
    with pytest.raises(InvalidIrError):
        _validates(compose, replace(tables, shapes=shapes))


def test_validation_rejects_an_enum_member_with_the_wrong_argument_count() -> None:
    compose, tables = _registered(_nominal(_CHOICE_DEF, _T), {_T: IntType()})
    enum_key, enum = next((k, v) for k, v in tables.shapes.items() if isinstance(v, EnumShape))
    members = tuple(replace(member, args=()) for member in enum.members)
    shapes = {**tables.shapes, enum_key: replace(enum, members=members)}
    with pytest.raises(InvalidIrError):
        _validates(compose, replace(tables, shapes=shapes))


def test_validation_rejects_a_stray_parameter_beside_an_unshaped_nominal() -> None:
    compose, tables = _array_template()
    descriptor_key = next(iter(tables.descriptors))
    descriptor = tables.descriptors[descriptor_key]
    term = NominalTerm(NominalId(987654), (ParamTerm(0),))
    tables.descriptors[descriptor_key] = replace(descriptor, term=term)
    with pytest.raises(InvalidIrError):
        _validates(compose, tables)


# ---------------------------------------------------------------------------
# Derivation preconditions and shallow validation
# ---------------------------------------------------------------------------


def test_derivation_rejects_terms_without_a_wire_form() -> None:
    boom = NominalId(1)
    display = NominalDisplay("Boom", ENTRY_ID, (), True)
    shapes = {boom: ExceptionShape(display, (), None)}
    for term in (UnitTerm(), NominalTerm(boom)):
        with pytest.raises(NoWireFormError):
            derive_schema_and_decode(term, shapes)
    with pytest.raises(NoWireFormError):
        derive_finite_encode_plan(UnitTerm(), shapes)
    with pytest.raises(NoWireFormError):
        derive_template_encode_plan(UnitTerm(), shapes)


@pytest.mark.parametrize("element", [FunctionType((), IntType()), BottomType()])
def test_array_of_non_wire_type_has_no_wire_form(element: Type) -> None:
    builder = ShapeBuilder(_TABLE)
    array = ArrayType(element)
    term = builder.term(array)
    assert builder.closure([term]) == {}
    assert render_term(term, {}) == repr(array)
    assert render_term(ArrayTerm(ParamTerm(0)), {}) == "array[$0]"
    with pytest.raises(NoWireFormError):
        derive_descriptor(term, {}, term)


def test_shallow_validation_does_not_consult_the_template_table() -> None:
    compose, tables = _array_template()
    broken = replace(compose, template_id=DescriptorId("missing"))
    program = _program((IrBind(_LOC, SymbolId(0), _decode(broken, "[]")),), tables)
    validate_ir(program, deep=False)


@pytest.mark.parametrize("base_shape", [None, RecordShape])
def test_validation_rejects_an_exception_shape_whose_base_is_no_exception_shape(
    base_shape: type[RecordShape] | None,
) -> None:
    compose, tables = _array_template()
    base = NominalId(987654)
    display = NominalDisplay("Boom", ENTRY_ID, (), True)
    shapes = {**tables.shapes, NominalId(1): ExceptionShape(display, (), base)}
    if base_shape is not None:
        shapes[base] = base_shape(display, 0, (), (), None, (), "Boom", None)
    with pytest.raises(InvalidIrError):
        _validates(compose, replace(tables, shapes=shapes))


def test_validation_rejects_a_parameter_in_a_descriptor_term() -> None:
    compose, tables = _array_template()
    descriptor_key = next(iter(tables.descriptors))
    descriptor = tables.descriptors[descriptor_key]
    tables.descriptors[descriptor_key] = replace(descriptor, term=ArrayTerm(ParamTerm(0)))
    with pytest.raises(InvalidIrError):
        _validates(compose, tables)


# ---------------------------------------------------------------------------
# Aliased types: one term, a display term naming the aliases
# ---------------------------------------------------------------------------


def _alias(typ: Type, name: str, *args: Type) -> Type:
    decl_id = next_decl_id()
    params = tuple(f"P{index}" for index in range(len(args)))
    _TABLE.register_alias(AliasDef(name, ENTRY_ID, (), decl_id, params, typ))
    return prepend_aliases(typ, (AliasRef(name, ENTRY_ID, (), decl_id, args),))


_A_ALIAS = _alias(TextType(), "A")


def _descriptor(tables: DescriptorTables, operand: IrExpr) -> TypeDescriptor:
    assert isinstance(operand, IrTypeDescriptor)
    return tables.descriptors[operand.descriptor_id]


@pytest.mark.parametrize("aliased_first", [True, False])
def test_one_term_with_two_displays_holds_two_descriptors(aliased_first: bool) -> None:
    link, tables = DescriptorTables(), DescriptorTables()
    registry = DescriptorRegistry(ShapeBuilder(_TABLE), link, tables)
    targets: list[Type] = [ArrayType(_A_ALIAS), ArrayType(TextType())]
    if not aliased_first:
        targets.reverse()

    operands = [registry.operand(target, {}, _LOC) for target in targets]
    found = {d.label: d for d in (_descriptor(tables, operand) for operand in operands)}

    assert set(found) == {"array[A]", "array[text]"}
    assert found["array[A]"].term == found["array[text]"].term
    assert found["array[A]"].decode == found["array[text]"].decode
    assert found["array[A]"] != found["array[text]"]
    assert len({found["array[A]"], found["array[text]"]}) == 2
    assert pickle.loads(pickle.dumps(found["array[A]"])) == found["array[A]"]
    for operand in operands:
        _validates(operand, tables)


def test_nested_alias_applications_spell_their_outermost_names() -> None:
    builder = ShapeBuilder(_TABLE)
    inner = _alias(ArrayType(_A_ALIAS), "Inner", _A_ALIAS)
    outer = _alias(ArrayType(inner), "Outer", inner)
    function = FunctionType((_alias(FunctionType((), IntType()), "Thunk"),), _A_ALIAS)
    unaliased = FunctionType((FunctionType((), IntType()),), _A_ALIAS)

    assert render_term(builder.display_term(outer), {}) == "Outer[Inner[A]]"
    assert render_term(builder.display_term(FunctionType((_A_ALIAS,), IntType())), {}) == "A -> int"
    assert render_term(builder.display_term(function), {}) == "Thunk -> A"
    assert render_term(builder.display_term(unaliased), {}) == "(() -> int) -> A"
    assert builder.term(outer) == ArrayTerm(ArrayTerm(ScalarTerm(ScalarKind.TEXT)))


def test_descriptor_display_skips_unnamed_alias_markers() -> None:
    marker = AliasRef("", ENTRY_ID, (), next_decl_id())
    marked = prepend_aliases(_A_ALIAS, (marker,))
    tables = DescriptorTables()
    registry = DescriptorRegistry(ShapeBuilder(_TABLE), DescriptorTables(), tables)

    operand = registry.operand(ArrayType(marked), {}, _LOC)

    assert _descriptor(tables, operand).label == "array[A]"
    _validates(operand, tables)


def test_a_nominal_only_an_alias_argument_names_is_published() -> None:
    link, tables = DescriptorTables(), DescriptorTables()
    registry = DescriptorRegistry(ShapeBuilder(_TABLE), link, tables)

    operand = registry.operand(ArrayType(_alias(TextType(), "Phantom", _FOO)), {}, _LOC)

    assert _descriptor(tables, operand).label == "array[Phantom[Foo]]"
    assert NominalId(_FOO.decl_id) in tables.shapes
    assert NominalId(_FOO.decl_id) in link.shapes
    _validates(operand, tables)


@pytest.mark.parametrize("aliased_first", [True, False])
def test_composition_substitutes_the_arguments_displays(aliased_first: bool) -> None:
    link, tables = DescriptorTables(), DescriptorTables()
    registry = DescriptorRegistry(ShapeBuilder(_TABLE), link, tables)
    plain = registry.operand(ArrayType(_T), {_T: IrConstText(_LOC, "evidence")}, _LOC)
    aliased = registry.operand(
        ArrayType(_alias(_T, "Id", _T)), {_T: IrConstText(_LOC, "evidence")}, _LOC
    )
    assert isinstance(plain, IrComposeDescriptor)
    assert isinstance(aliased, IrComposeDescriptor)
    assert plain.template_id != aliased.template_id
    arguments = [
        _descriptor(tables, registry.operand(typ, {}, _LOC))
        for typ in ([_A_ALIAS, TextType()] if aliased_first else [TextType(), _A_ALIAS])
    ]

    composer = DescriptorComposer(tables.templates, tables.shapes)
    labels = {
        composer.compose(operand.template_id, (argument,)).label
        for operand in (plain, aliased)
        for argument in arguments
    }

    assert labels == {"array[A]", "array[text]", "array[Id[A]]", "array[Id[text]]"}


def test_an_aliased_type_variable_composes_its_evidence_under_the_alias() -> None:
    tables = DescriptorTables()
    registry = DescriptorRegistry(ShapeBuilder(_TABLE), DescriptorTables(), tables)
    evidence = IrConstText(_LOC, "evidence")

    assert registry.operand(_T, {_T: evidence}, _LOC) is evidence
    composed = registry.operand(_alias(_T, "Id", _T), {_T: evidence}, _LOC)

    assert isinstance(composed, IrComposeDescriptor)
    assert composed.args == (evidence,)
    argument = build_type_descriptor(IntType(), ShapeBuilder(_TABLE))
    composer = DescriptorComposer(tables.templates, tables.shapes)
    assert composer.compose(composed.template_id, (argument,)).label == "Id[int]"
    _validates(replace(composed, args=(registry.operand(IntType(), {}, _LOC),)), tables)


def test_linked_modules_merge_descriptors_differing_in_display() -> None:
    link = DescriptorTables()
    modules = [DescriptorTables(), DescriptorTables()]
    for target, tables in zip((ArrayType(_A_ALIAS), ArrayType(TextType())), modules, strict=True):
        DescriptorRegistry(ShapeBuilder(_TABLE), link, tables).operand(target, {}, _LOC)

    merged = DescriptorTables()
    for tables in modules:
        merge_tables(merged, tables)

    assert merged == link
    assert sorted(d.label for d in merged.descriptors.values()) == ["array[A]", "array[text]"]


def test_an_alias_leaves_schemas_unchanged() -> None:
    builder = ShapeBuilder(_TABLE)
    plain = _nominal(_BOX_DEF, ArrayType(TextType()))
    aliased = _nominal(_BOX_DEF, _alias(ArrayType(_A_ALIAS), "Texts"))

    assert derive_schema_and_decode(builder.term(aliased), _shapes_of(builder, aliased)) == (
        derive_schema_and_decode(builder.term(plain), _shapes_of(builder, plain))
    )
    described, expected = (build_type_descriptor(t, builder) for t in (aliased, plain))
    assert described.label == "Box[Texts]"
    assert (described.term, described.decode, described.target, described.codec) == (
        expected.term,
        expected.decode,
        expected.target,
        expected.codec,
    )


def _shapes_of(builder: ShapeBuilder, typ: Type) -> Mapping[NominalId, NominalShape]:
    return builder.closure([builder.term(typ)])


def test_validation_rejects_an_alias_outside_display_terms() -> None:
    tables = DescriptorTables()
    registry = DescriptorRegistry(ShapeBuilder(_TABLE), DescriptorTables(), tables)
    operand = registry.operand(ArrayType(_A_ALIAS), {}, _LOC)
    descriptor = _descriptor(tables, operand)
    assert isinstance(operand, IrTypeDescriptor)
    tables.descriptors[operand.descriptor_id] = replace(descriptor, term=descriptor.display)

    with pytest.raises(InvalidIrError):
        _validates(operand, tables)
