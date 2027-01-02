"""IR evaluation tests for casts (`as` / `as?`) via IrConvert and descriptor-backed conversions.

Exercises the IR pipeline across the full conversion matrix.  Golden lowering tests pin
the resolved conversion/strategy shapes.  Unit tests exercise the typeless decode walk directly
(its error branches are shadowed by JSON-Schema validation on the real cast path).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from functools import partial

import pytest

from agnette.agl.eval.conversions import AglCastConversion, run_convert, run_decode
from agnette.agl.eval.conversions import decode_value as _decode
from agnette.agl.ir.builtin_nominals import NO_BUILTIN_DECLARATIONS
from agnette.agl.ir.contracts import (
    ArrayDecode,
    ArrayEncode,
    ConversionFailureMode,
    ConversionStrategy,
    DecodeRecipe,
    DecodeSchema,
    DecodeSource,
    DictDecode,
    DictEncode,
    DictKeyForm,
    EncodeDefinition,
    EncodePlan,
    EncodeSchema,
    EnumDecode,
    EnumEncode,
    ExceptionEncode,
    ExceptionFieldEncode,
    FieldDecode,
    FieldEncode,
    JsonEncoding,
    RecordDecode,
    RecordEncode,
    RefDecode,
    RefEncode,
    ScalarDecode,
    ScalarEncode,
    ScalarKind,
    TargetContractRequest,
    TypeDescriptor,
    TypeParameterEncode,
    VariantDecode,
    VariantEncode,
)
from agnette.agl.ir.ids import DescriptorId, Location, NominalId, SourceId
from agnette.agl.ir.nodes import (
    IrBind,
    IrConstText,
    IrConvert,
    IrDecode,
    IrLoad,
    IrNominalCast,
    IrSequence,
    IrTypeDescriptor,
)
from agnette.agl.ir.program import (
    NominalDescriptor,
    NominalKind,
    ValueDescriptors,
    VariantDescriptor,
)
from agnette.agl.ir.type_terms import ScalarTerm
from agnette.agl.ir.validate import validate_ir
from agnette.agl.modules.ids import ENTRY_ID
from agnette.agl.runtime.option import none_value, some_value
from agnette.agl.runtime.render import render_value
from agnette.agl.semantics.shapes import ShapeBuilder
from agnette.agl.semantics.type_table import TypeTable
from agnette.agl.semantics.types import IntType
from agnette.agl.semantics.values import (
    ArrayValue,
    BoolValue,
    DecimalValue,
    DictValue,
    ExceptionValue,
    IntValue,
    JsonValue,
    RecordValue,
    TextValue,
    Value,
)
from agnette.agl.type_schema import build_type_descriptor
from agnette.agl.zones import ParamZone
from tests.agl.ir_harness import (
    evaluate_ir,
    evaluate_ir_raises,
    inline_main_items,
    lower_inline_ir,
)

_EMPTY_DESCRIPTORS = ValueDescriptors(nominals={}, functions={}, exception_field_encodes={})


def _no_defaults(nominal: NominalId, field_index: int) -> Value:
    raise AssertionError("no field default expected")


@dataclass(frozen=True)
class _Cast:
    """A hand-built cast node with the descriptor table entry backing a decoding one."""

    node: IrConvert | IrDecode
    descriptor: TypeDescriptor | None = None


_LOC = Location(source_id=SourceId(0), start_offset=0, end_offset=1, start_line=1, start_col=0)
_DESCRIPTOR_KEY = DescriptorId("test")


def _convert(conversion: ConversionStrategy | JsonEncoding, source: str, target: str) -> _Cast:
    return _Cast(
        IrConvert(
            location=_LOC,
            value=IrConstText(_LOC, "x"),
            conversion=conversion,
            source_label=source,
            target_label=target,
            failure_mode=ConversionFailureMode.RAISE_CAST_ERROR,
        )
    )


def _simple(strategy: ConversionStrategy, source_label: str, target_label: str) -> _Cast:
    """A total cast realized by *strategy*."""
    return _convert(strategy, source_label, target_label)


def _to_json(
    source_label: str,
    target_label: str,
    encode: EncodeSchema,
    definitions: tuple[EncodeDefinition, ...] = (),
) -> _Cast:
    """An ``as json`` cast encoding by *encode* and its *definitions*."""
    return _convert(JsonEncoding(encode, definitions), source_label, target_label)


def _decode_cast(
    source: DecodeSource,
    source_label: str,
    target_label: str,
    json_schema: str,
    decode: DecodeSchema,
    defs: tuple[tuple[str, DecodeSchema], ...] = (),
) -> _Cast:
    """A fallible cast decoding a *source* kind value into the described target type."""
    return _Cast(
        IrDecode(
            location=_LOC,
            value=IrConstText(_LOC, "x"),
            descriptor=IrTypeDescriptor(_LOC, _DESCRIPTOR_KEY),
            source=source,
            source_label=source_label,
            failure_mode=ConversionFailureMode.RAISE_CAST_ERROR,
        ),
        TypeDescriptor(
            label=target_label,
            codec="json",
            decode=DecodeRecipe(json_schema, decode, defs),
            target=TargetContractRequest(json_schema=json_schema),
            term=ScalarTerm(ScalarKind.INT),
            display=ScalarTerm(ScalarKind.INT),
        ),
    )


def _run(cast: _Cast, value: Value) -> Value:
    """Execute *cast*'s conversion against *value*."""
    if isinstance(cast.node, IrConvert):
        return run_convert(
            cast.node,
            value,
            _EMPTY_DESCRIPTORS,
            default_resolver=_no_defaults,
            render=partial(render_value, descriptors=_EMPTY_DESCRIPTORS),
        )
    assert cast.descriptor is not None
    return run_decode(cast.node, value, cast.descriptor, default_resolver=_no_defaults)


def _lower(source: str):
    return lower_inline_ir(source)


# ---------------------------------------------------------------------------
# IR evaluation tests — total casts (`as`)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("let x = 3 as decimal\n()\n", DecimalValue(Decimal(3))),
        ("let x = 42 as int\n()\n", IntValue(42)),
        ("let x = 42 as text\n()\n", TextValue("42")),
        ("let x = 4.5 as text\n()\n", TextValue("4.5")),
        ("let x = true as text\n()\n", TextValue("true")),
        ("let x = [1, 2, 3] as text\n()\n", TextValue("[1, 2, 3]")),
        ('let x = {"k": 1} as text\n()\n', TextValue('{"k": 1}')),
        ("let x = 42 as json\n()\n", JsonValue(42)),
        ('let x = "hi" as json\n()\n', JsonValue("hi")),
        ("let x = [1, 2] as json\n()\n", JsonValue([1, 2])),
    ],
)
def test_total_cast_agrees(source: str, expected: Value) -> None:
    assert evaluate_ir(source)["x"] == expected


#: A real out-of-range int, computed at runtime via `.pow()` rather than
#: spelled as a million-digit literal. The bit-length range check rejects
#: this cheaply, without ever constructing a ``Decimal`` from it.
_HUGE_INT_EXPR = "2.pow(3400000)"


def test_widen_int_to_decimal_overflow_raises_arithmetic_error() -> None:
    """`as decimal` on an int outside the pinned context's range raises ArithmeticError."""
    ir_exc = evaluate_ir_raises(f"let n = {_HUGE_INT_EXPR}\nlet x = n as decimal\n()\n")
    assert ir_exc.type_name == "ArithmeticError"
    assert ir_exc.fields["operation"] == "as decimal"


def test_widen_int_to_decimal_overflow_as_question_returns_none() -> None:
    """`as? decimal` on an int outside the pinned context's range yields ``None``, never raising."""
    # Loads full stdlib for `.pow()`, so `None`'s nominal differs from
    # `_none()`'s `NO_BUILTIN_DECLARATIONS` table; the `Option::None` shape
    # (no fields, unlike `Some`'s `value` field) is what a structural check
    # without pinning that table's specific nominal id can assert.
    ir = evaluate_ir(f"let n = {_HUGE_INT_EXPR}\nlet r = n as? decimal\n()\n")
    assert isinstance(ir["r"], RecordValue)
    assert ir["r"].fields == {}


def test_array_int_ref_to_json() -> None:
    """let a: array[int] = [1, 2]; let j: json = a as json  — explicit cast, whole-array."""
    source = "let a: array[int] = [1, 2]\nlet j: json = a as json\n()\n"
    ir = evaluate_ir(source)
    assert ir["j"] == JsonValue([1, 2])


def test_dict_int_ref_to_json() -> None:
    """let d: dict[text, int] = {"k": 5}; let j: json = d as json  — explicit cast, whole-dict."""
    source = 'let d: dict[text, int] = {"k": 5}\nlet j: json = d as json\n()\n'
    ir = evaluate_ir(source)
    assert ir["j"] == JsonValue({"k": 5})


def test_record_and_enum_render_and_json() -> None:
    source = """\
record Foo
  a: int
enum Color | Red | Blue
let r-text = Foo(a = 1) as text
let r-json = Foo(a = 1) as json
let c-text = Color::Red() as text
let c-json = Color::Red() as json
()
"""
    values = evaluate_ir(source)
    assert values["r-text"] == TextValue("Foo(a = 1)")
    assert values["r-json"] == JsonValue({"a": 1})
    assert values["c-text"] == TextValue("Color::Red")
    # The constructor is member-record typed, not widened to the enum.
    assert values["c-json"] == JsonValue({})


# ---------------------------------------------------------------------------
# IR evaluation tests — fallible casts (`as`), success paths (covers every scalar decode leaf)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('let x = "42" as int\n()\n', IntValue(42)),
        ('let x = "4.5" as decimal\n()\n', DecimalValue(Decimal("4.5"))),
        ('let x = "true" as bool\n()\n', BoolValue(True)),
        ('let x = "4.0" as int\n()\n', IntValue(4)),
        (
            'let x = "[1, 2, 3]" as array[int]\n()\n',
            ArrayValue([IntValue(1), IntValue(2), IntValue(3)]),
        ),
        (
            'let x = "[\\"a\\", \\"b\\"]" as array[text]\n()\n',
            ArrayValue([TextValue("a"), TextValue("b")]),
        ),
        ('let x = "[1, 2]" as array[json]\n()\n', ArrayValue([JsonValue(1), JsonValue(2)])),
        (
            'let x = "{\\"k\\": [1, 2]}" as dict[text, array[int]]\n()\n',
            DictValue({"k": ArrayValue([IntValue(1), IntValue(2)])}),
        ),
    ],
)
def test_fallible_text_cast_success_agrees(source: str, expected: Value) -> None:
    assert evaluate_ir(source)["x"] == expected


def test_decimal_to_int_integral_agrees() -> None:
    assert evaluate_ir("let x = 4.0 as int\n()\n")["x"] == IntValue(4)


def test_text_to_record_and_nested_agrees() -> None:
    source = """\
record Foo
  a: int
let one = "{\\"a\\": 1}" as Foo
let many = "[{\\"a\\": 1}, {\\"a\\": 2}]" as array[Foo]
let expected-one = Foo(a = 1)
let expected-two = Foo(a = 2)
()
"""
    values = evaluate_ir(source)
    assert values["one"] == values["expected-one"]
    assert values["many"] == ArrayValue([values["expected-one"], values["expected-two"]])


def test_text_to_enum_agrees() -> None:
    source = """\
enum Color | Red | Blue
let x = "\\"Red\\"" as Color
let expected = Color::Red()
()
"""
    values = evaluate_ir(source)
    assert values["x"] == values["expected"]


def test_text_to_enum_with_fields_agrees() -> None:
    source = """\
enum Shape | Circle(radius: decimal) | Square(side: decimal)
let x = "{\\"$case\\": \\"Circle\\", \\"radius\\": 2.5}" as Shape
let expected = Shape::Circle(radius = 2.5)
()
"""
    values = evaluate_ir(source)
    assert values["x"] == values["expected"]


def test_json_to_typed_agrees() -> None:
    source = """\
let j = 42 as json
let x = j as int
()
"""
    values = evaluate_ir(source)
    assert values["j"] == JsonValue(42)
    assert values["x"] == IntValue(42)


# ---------------------------------------------------------------------------
# IR evaluation tests — fallible casts that raise CastError (`as`)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "let x = 4.5 as int\n()\n",  # non-integral narrowing
        'let x = "nope" as int\n()\n',  # strict parse failure
        'let x = "true" as int\n()\n',  # schema mismatch
    ],
)
def test_cast_raises_cast_error(source: str) -> None:
    ir_exc = evaluate_ir_raises(source)
    assert ir_exc.type_name == "CastError"
    assert "'int'" in str(ir_exc.fields["message"])


_MISSING_MEMBER_SOURCES = (
    """\
record Foo
  a: int
let x = "{}" as Foo
()
""",
    """\
enum Color | Red | Blue
let x = "{\\"$case\\": \\"Purple\\"}" as Color
()
""",
)


@pytest.mark.parametrize("source", _MISSING_MEMBER_SOURCES)
def test_cast_missing_field_and_unknown_variant_raise(source: str) -> None:
    ir_exc = evaluate_ir_raises(source)
    assert ir_exc.type_name == "CastError"


# ---------------------------------------------------------------------------
# IR evaluation tests — JSON-Schema validation rejects undeclared properties
#
# Record and enum-variant schemas are closed (``additionalProperties: false``).
# The decode walk itself only reads the fields it knows about, so a payload
# carrying an undeclared property is caught by schema validation alone.
# ---------------------------------------------------------------------------


_UNDECLARED_PROPERTY_SOURCES = {
    "record": """\
record Foo
  a: int
let x = "{\\"a\\": 1, \\"extra\\": 9}" as Foo
()
""",
    "nested_record": """\
record Inner
  n: int
record Outer
  inner: Inner
let x = "{\\"inner\\": {\\"n\\": 1, \\"extra\\": 9}}" as Outer
()
""",
    "record_in_array": """\
record Foo
  a: int
let x = "[{\\"a\\": 1, \\"extra\\": 9}]" as array[Foo]
()
""",
    "enum_variant": """\
enum Shape
  | Circle(radius: int)
  | Square(side: int)
let x = "{\\"$case\\": \\"Circle\\", \\"radius\\": 1, \\"extra\\": 9}" as Shape
()
""",
}


@pytest.mark.parametrize("shape", sorted(_UNDECLARED_PROPERTY_SOURCES))
def test_cast_rejects_undeclared_property(shape: str) -> None:
    """An undeclared JSON property fails the cast rather than being silently dropped."""
    source = _UNDECLARED_PROPERTY_SOURCES[shape]
    ir_exc = evaluate_ir_raises(source)
    assert ir_exc.type_name == "CastError"


@pytest.mark.parametrize("shape", sorted(_UNDECLARED_PROPERTY_SOURCES))
def test_as_question_is_none_for_undeclared_property(shape: str) -> None:
    """The total form of the same cast reports failure instead of raising."""
    source = _UNDECLARED_PROPERTY_SOURCES[shape].replace(" as ", " as? ", 1)
    assert evaluate_ir(source, default_stdlib=False)["x"] == _none()


def test_cast_reports_schema_errors_in_canonical_keyword_order() -> None:
    """A cast validates against the key-sorted schema, so errors list in that keyword order."""
    source = """\
record Node
  tag: text
  v: int
let x = "{\\"v\\": \\"z\\", \\"extra\\": 1}" as Node
()
"""
    message = str(evaluate_ir_raises(source).fields["message"])
    positions = [message.index(part) for part in ("'extra'", '"z"', "missing field 'tag'")]
    assert positions == sorted(positions)


# ---------------------------------------------------------------------------
# IR evaluation tests — `as?` yields `Option`
#
# These run without the standard library, so the minted members carry the
# reserved fallback identities the same helpers build here.
# ---------------------------------------------------------------------------


def _some(payload: Value) -> RecordValue:
    """The ``Option::Some`` a successful `as?` conversion yields."""
    return some_value(payload, nominals=NO_BUILTIN_DECLARATIONS, declared=True)


def _none() -> RecordValue:
    """The ``Option::None`` a failed `as?` conversion yields."""
    return none_value(nominals=NO_BUILTIN_DECLARATIONS, declared=True)


@pytest.mark.parametrize(
    "source,expected",
    [
        ("let r = 42 as? text\n()\n", _some(TextValue("42"))),
        ("let r = 42 as? json\n()\n", _some(JsonValue(42))),
        ("let r = 3 as? decimal\n()\n", _some(DecimalValue(Decimal(3)))),
        ('let r = "42" as? int\n()\n', _some(IntValue(42))),
        ('let r = "nope" as? int\n()\n', _none()),
        ("let r = 4.5 as? int\n()\n", _none()),
        ("let r = 4.0 as? int\n()\n", _some(IntValue(4))),
    ],
)
def test_as_question_returns_option(source: str, expected: RecordValue) -> None:
    ir = evaluate_ir(source, default_stdlib=False)
    assert ir["r"] == expected


def test_total_as_question_evaluates_source() -> None:
    source = """\
let x = 5
let r = x as? text
()
"""
    ir = evaluate_ir(source, default_stdlib=False)
    assert ir["r"] == _some(TextValue("5"))
    assert ir["x"] == IntValue(5)


# ---------------------------------------------------------------------------
# Golden lowering tests
# ---------------------------------------------------------------------------


def _program_bound_value(prog, name: str):
    """Return the lowered value bound to *name* in an already lowered program.

    Taking the program rather than the source lets one test read several
    bindings out of a single lowering instead of re-running the whole
    frontend once per name.
    """
    for node in inline_main_items(prog):
        if isinstance(node, IrBind):
            desc = prog.symbols.get(node.symbol)
            if desc is not None and desc.public_name == name:
                return node.value
            continue
        if not isinstance(node, IrSequence):
            continue
        root_capture, leaf = node.items
        if not isinstance(root_capture, IrBind) or not isinstance(leaf, IrSequence):
            continue
        binder = leaf.items[0]
        if isinstance(binder, IrBind):
            desc = prog.symbols.get(binder.symbol)
            if desc is not None and desc.public_name == name:
                return root_capture.value
    raise AssertionError(f"no let root capture for {name!r}")


def _bound_value(source: str, name: str):
    return _program_bound_value(_lower(source), name)


def _decode_recipe(program, node: IrDecode) -> DecodeRecipe:
    assert isinstance(node.descriptor, IrTypeDescriptor)
    recipe = program.type_descriptors[node.descriptor.descriptor_id].decode
    assert recipe is not None
    return recipe


def test_golden_as_lowers_to_ir_convert_raise() -> None:
    program = _lower('let x = "42" as int\n()\n')
    value = _program_bound_value(program, "x")
    assert isinstance(value, IrDecode)
    assert value.failure_mode is ConversionFailureMode.RAISE_CAST_ERROR
    assert value.source is DecodeSource.TEXT
    recipe = _decode_recipe(program, value)
    assert recipe.json_schema
    assert recipe.decode == ScalarDecode(ScalarKind.INT)


def test_golden_fallible_as_question_lowers_to_ir_convert_return_bool() -> None:
    value = _bound_value('let r = "42" as? int\n()\n', "r")
    assert isinstance(value, IrDecode)
    assert value.failure_mode is ConversionFailureMode.RETURN_OPTION


def test_nominal_downcasts_lower_to_identity_checks() -> None:
    source = """\
enum Shape | Circle(radius: int) | Square
let shape: Shape = Circle(radius = 2)
let circle = shape as Shape::Circle
let is-circle = shape as? Shape::Circle
let is-square = shape as? Shape::Square
let upcast = Circle(radius = 3) as? Shape
()
"""
    # Lowered and evaluated without the standard library, so the enum's own
    # identities and the minted Option members agree across both runs.
    program = lower_inline_ir(source, default_stdlib=False)
    circle = _program_bound_value(program, "circle")
    is_circle = _program_bound_value(program, "is-circle")
    is_square = _program_bound_value(program, "is-square")
    upcast = _program_bound_value(program, "upcast")
    assert isinstance(circle, IrNominalCast) and circle.test_only is False
    assert isinstance(is_circle, IrNominalCast) and is_circle.test_only is True
    assert isinstance(is_square, IrNominalCast) and is_square.test_only is True
    assert isinstance(upcast, IrConvert)
    validate_ir(program, deep=True)
    values = evaluate_ir(source, default_stdlib=False)
    circle_nominal = circle.nominals[0]
    assert values["circle"] == RecordValue(circle_nominal, {"radius": IntValue(2)})
    assert values["is-circle"] == _some(RecordValue(circle_nominal, {"radius": IntValue(2)}))
    assert values["is-square"] == _none()
    assert values["upcast"] == _some(RecordValue(circle_nominal, {"radius": IntValue(3)}))


# ---------------------------------------------------------------------------
# Exception casts and `is`: ancestry-conformant downcasts, no-op upcasts
# ---------------------------------------------------------------------------

_HIERARCHY = """\
exception Problem extends Exception
  code: int
exception Detailed extends Problem
  detail: text
exception VeryDetailed extends Detailed
  hint: text
"""


def test_exception_upcast_as_lowers_to_the_operand() -> None:
    """An `as` upcast, including to the root, is the operand with no wrapping node."""
    source = f"""\
{_HIERARCHY}
let d = Detailed(message = "m", code = 1, detail = "x")
let p = d as Problem
let root = d as Exception
()
"""
    program = lower_inline_ir(source, default_stdlib=False)
    assert isinstance(_program_bound_value(program, "p"), IrLoad)
    assert isinstance(_program_bound_value(program, "root"), IrLoad)


def test_exception_upcast_as_question_lowers_to_noop_convert() -> None:
    """An `as?` upcast still runs the NOOP conversion (wrapped in `Some`), never a nominal test."""
    source = f"""\
{_HIERARCHY}
let p = Problem(message = "m", code = 1)
let r = p as? Exception
()
"""
    program = lower_inline_ir(source, default_stdlib=False)
    r_lowered = _program_bound_value(program, "r")
    assert isinstance(r_lowered, IrConvert)
    assert r_lowered.conversion is ConversionStrategy.NOOP
    assert r_lowered.failure_mode is ConversionFailureMode.RETURN_OPTION
    validate_ir(program, deep=True)
    values = evaluate_ir(source, default_stdlib=False)
    assert values["r"] == _some(values["p"])
    assert isinstance(values["r"], RecordValue)
    assert values["r"].fields["value"] is values["p"]


def test_exception_downcast_lowers_to_a_single_exception_nominal() -> None:
    source = f"""\
{_HIERARCHY}
let p: Problem = Detailed(message = "m", code = 1, detail = "x")
let back = p as Detailed
let maybe = p as? Detailed
()
"""
    program = lower_inline_ir(source, default_stdlib=False)
    back = _program_bound_value(program, "back")
    maybe = _program_bound_value(program, "maybe")
    assert isinstance(back, IrNominalCast) and back.test_only is False
    assert isinstance(maybe, IrNominalCast) and maybe.test_only is True
    assert len(back.nominals) == 1
    assert program.nominals[back.nominals[0]].kind is NominalKind.EXCEPTION
    validate_ir(program, deep=True)


def test_exception_downcast_accepts_the_exact_type_and_a_multi_level_descendant() -> None:
    source = f"""\
{_HIERARCHY}
let exact = (Detailed(message = "m", code = 1, detail = "x") as Problem) as Detailed
let deep = (VeryDetailed(message = "m", code = 2, detail = "y", hint = "h") as Problem) as Detailed
()
"""
    values = evaluate_ir(source, default_stdlib=False)
    assert isinstance(values["exact"], ExceptionValue)
    assert values["exact"].fields["detail"] == TextValue("x")
    assert isinstance(values["deep"], ExceptionValue)
    assert values["deep"].fields["hint"] == TextValue("h")


def test_exception_downcast_rejects_a_sibling_value() -> None:
    source = f"""\
{_HIERARCHY}
exception Other extends Problem
  note: text
let p: Problem = Other(message = "m", code = 1, note = "n")
let maybe = p as? Detailed
()
"""
    assert evaluate_ir(source, default_stdlib=False)["maybe"] == _none()


def test_exception_downcast_cast_error_reports_the_static_source_type() -> None:
    """`source-type` is the static (annotated) source type, not the runtime type."""
    source = f"""\
{_HIERARCHY}
let d = Detailed(message = "m", code = 1, detail = "x")
let p: Problem = d
let bad = p as VeryDetailed
()
"""
    ir_exc = evaluate_ir_raises(source, default_stdlib=False)
    assert ir_exc.type_name == "CastError"
    assert ir_exc.fields["source-type"] == "Problem"
    assert ir_exc.fields["target-type"] == "VeryDetailed"
    assert ir_exc.fields["raw"] == 'Detailed(message = "m", code = 1, detail = "x")'


def test_exception_cast_returns_the_same_value_with_no_copy() -> None:
    source = f"""\
{_HIERARCHY}
let d = Detailed(message = "m", code = 1, detail = "x")
let up = d as Problem
let down = up as Detailed
let maybe = up as? Detailed
()
"""
    values = evaluate_ir(source, default_stdlib=False)
    assert values["up"] is values["d"]
    assert values["down"] is values["d"]
    assert isinstance(values["maybe"], RecordValue)
    assert values["maybe"].fields["value"] is values["d"]


def test_golden_total_as_question_lowers_to_ir_convert() -> None:
    value = _bound_value("let r = 3 as? decimal\n()\n", "r")
    assert isinstance(value, IrConvert)
    assert value.failure_mode is ConversionFailureMode.RETURN_OPTION
    assert value.conversion is ConversionStrategy.WIDEN_INT_TO_DECIMAL


_ALIASES = """\
type Name = text
type Ref = text
type Names = array[Name]
"""


def test_noop_as_lowers_to_the_operand() -> None:
    """An `as` that keeps its value, through aliases or not, adds no node."""
    program = _lower(
        f"{_ALIASES}"
        'let raw = "a"\n'
        "let texts = [raw]\n"
        "let same = raw as text\n"
        "let name = raw as Name\n"
        "let sibling = name as Ref\n"
        "let back = name as text\n"
        "let names = texts as Names\n"
        "()\n"
    )
    for bound in ("same", "name", "sibling", "back", "names"):
        assert isinstance(_program_bound_value(program, bound), IrLoad), bound


def test_noop_as_keeps_the_value_itself() -> None:
    values = evaluate_ir(
        f"{_ALIASES}"
        'let texts = ["a"]\n'
        "let names = texts as Names\n"
        "let back = names as array[text]\n"
        "()\n"
    )
    assert values["names"] is values["texts"]
    assert values["back"] is values["texts"]


def test_noop_as_around_a_rendering_keeps_its_custom_show() -> None:
    values = evaluate_ir(
        f"{_ALIASES}"
        "record Point\n"
        "  x: int\n"
        "instance Show[Point]\n"
        '  def show(self) -> text = "custom"\n'
        "let shown = (Point(x = 1) as text) as Name\n"
        "()\n"
    )
    assert values["shown"] == TextValue("custom")


def _strategy_of(program, name: str) -> ConversionStrategy:
    value = _program_bound_value(program, name)
    assert isinstance(value, IrConvert)
    assert isinstance(value.conversion, ConversionStrategy)
    return value.conversion


def test_golden_widen_and_render_and_tojson_strategies() -> None:
    program = _lower(
        "let widened = 3 as decimal\nlet rendered = 42 as text\nlet encoded = 42 as json\n()\n"
    )

    assert _strategy_of(program, "widened") is ConversionStrategy.WIDEN_INT_TO_DECIMAL
    assert _strategy_of(program, "rendered") is ConversionStrategy.RENDER_TO_TEXT
    encoded = _program_bound_value(program, "encoded")
    assert isinstance(encoded, IrConvert)
    assert isinstance(encoded.conversion, JsonEncoding)


def test_golden_finite_scalar_json_cast_uses_a_static_plan() -> None:
    value = _bound_value("let x = 42 as json\n()\n", "x")
    assert isinstance(value, IrConvert)
    assert isinstance(value.conversion, JsonEncoding)
    assert value.conversion.encode == ScalarEncode(ScalarKind.INT)
    assert value.conversion.definitions == ()


def test_golden_finite_recursive_json_cast_uses_a_static_plan() -> None:
    value = _bound_value(
        "enum Tree | Leaf | Node(children: array[Tree])\n"
        "let tree: Tree = Tree::Leaf\nlet x = tree as json\n()\n",
        "x",
    )
    assert isinstance(value, IrConvert)
    assert isinstance(value.conversion, JsonEncoding)
    assert isinstance(value.conversion.encode, RefEncode)
    assert value.conversion.definitions


def test_golden_growing_recursive_json_cast_uses_a_generic_template_plan() -> None:
    value = _bound_value(
        "record Pair[A, B]\n"
        "  first: A\n"
        "  second: B\n"
        "enum Perfect[T]\n"
        "  | Single(value: T)\n"
        "  | Succ(next: Perfect[Pair[T, T]])\n"
        "let p: Perfect[int] = Single(value = 1)\n"
        "let encoded = p as json\n"
        "()\n",
        "encoded",
    )
    assert isinstance(value, IrConvert)
    assert isinstance(value.conversion, JsonEncoding)
    # A growing source cannot name a concrete instantiation, so its plan is a
    # reference into parameterized declaration templates rather than a walk.
    assert isinstance(value.conversion.encode, RefEncode)
    assert any(definition.parameter_count > 0 for definition in value.conversion.definitions)


_BOTTOM_JSON_CAST_SOURCES = (
    'let result: json = (raise Abort(message = "stop")) as json\n()\n',
    'let result = (raise Abort(message = "stop")) as? json\n()\n',
)


@pytest.mark.parametrize("source", _BOTTOM_JSON_CAST_SOURCES)
def test_bottom_json_cast_preserves_the_raised_source(source: str) -> None:
    raised = evaluate_ir_raises(source)
    assert raised.type_name == "Abort"
    assert raised.fields["message"] == "stop"


@pytest.mark.parametrize(("operator", "result_type"), [("as", "T"), ("as?", "Option[T]")])
def test_bottom_cast_to_type_parameter_preserves_the_raised_source(
    operator: str, result_type: str
) -> None:
    raised = evaluate_ir_raises(
        f'def fail[T]() -> {result_type} = (raise RangeError(message = "expected")) {operator} T\n'
        "let result = fail::[int]()\n"
        "()\n"
    )
    assert raised.type_name == "RangeError"
    assert raised.fields["message"] == "expected"


def test_golden_nested_decode_schema_shape() -> None:
    program = _lower('let x = "{\\"k\\": [1, 2]}" as dict[text, array[int]]\n()\n')
    value = _program_bound_value(program, "x")
    assert isinstance(value, IrDecode)
    assert _decode_recipe(program, value).decode == DictDecode(
        DictKeyForm.OBJECT_TEXT,
        ScalarDecode(ScalarKind.TEXT),
        ArrayDecode(ScalarDecode(ScalarKind.INT)),
    )


def test_golden_decimal_to_int_strategy() -> None:
    value = _bound_value("let x = 4.0 as int\n()\n", "x")
    assert isinstance(value, IrConvert)
    assert value.conversion is ConversionStrategy.NARROW_DECIMAL_TO_INT


_NARROW_FAILURES = [Decimal("4.5"), Decimal("-0.1")]


@pytest.mark.parametrize("narrowed", _NARROW_FAILURES + [Decimal("4"), Decimal("1E+400")])
def test_decimal_narrowing_agrees_with_decoding_the_int_descriptor(narrowed: Decimal) -> None:
    """Narrowing succeeds or fails exactly as decoding the value into ``int`` would."""
    int_descriptor = build_type_descriptor(IntType(), ShapeBuilder(TypeTable()))
    via_decode = _Cast(
        IrDecode(
            location=_LOC,
            value=IrConstText(_LOC, "x"),
            descriptor=IrTypeDescriptor(_LOC, _DESCRIPTOR_KEY),
            source=DecodeSource.JSON,
            source_label="decimal",
            failure_mode=ConversionFailureMode.RAISE_CAST_ERROR,
        ),
        int_descriptor,
    )
    narrow = _convert(ConversionStrategy.NARROW_DECIMAL_TO_INT, "decimal", "int")

    def outcome(cast: _Cast, value: Value) -> object:
        try:
            return _run(cast, value)
        except AglCastConversion as exc:
            return type(exc), exc.message

    assert outcome(narrow, DecimalValue(narrowed)) == outcome(via_decode, JsonValue(narrowed))
    if narrowed in _NARROW_FAILURES:
        assert isinstance(outcome(narrow, DecimalValue(narrowed)), tuple)


# ---------------------------------------------------------------------------
# Unit tests — typeless decode walk (_decode)
#
# These error branches in runtime.convert.decode_value are shadowed by
# JSON-Schema validation on the real cast path, so they are exercised directly.
# ---------------------------------------------------------------------------

_RED = NominalId(1)
_FOO = NominalId(2)
_TREE = NominalId(3)


def test_decode_scalar_success_branches() -> None:
    assert _decode(ScalarDecode(ScalarKind.TEXT), "a") == TextValue("a")
    assert _decode(ScalarDecode(ScalarKind.INT), 7) == IntValue(7)
    assert _decode(ScalarDecode(ScalarKind.DECIMAL), Decimal("1.5")) == DecimalValue(Decimal("1.5"))
    assert _decode(ScalarDecode(ScalarKind.DECIMAL), 5) == DecimalValue(Decimal(5))
    assert _decode(ScalarDecode(ScalarKind.BOOL), True) == BoolValue(True)
    assert _decode(ScalarDecode(ScalarKind.JSON), {"k": 1}) == JsonValue({"k": 1})


@pytest.mark.parametrize(
    "schema,obj,message",
    [
        (ScalarDecode(ScalarKind.TEXT), 5, "expected string, got 5"),
        (ScalarDecode(ScalarKind.INT), True, "expected integer, got true"),
        (ScalarDecode(ScalarKind.INT), "x", 'expected integer, got "x"'),
        (ScalarDecode(ScalarKind.DECIMAL), True, "expected number, got true"),
        (ScalarDecode(ScalarKind.DECIMAL), "x", 'expected number, got "x"'),
        (ScalarDecode(ScalarKind.BOOL), 1, "expected boolean, got 1"),
        (ArrayDecode(ScalarDecode(ScalarKind.INT)), 5, "expected array, got 5"),
        (
            RecordDecode(
                _FOO,
                "Foo",
                (
                    FieldDecode(
                        "a", "a", ScalarDecode(ScalarKind.INT), zone=ParamZone.STANDARD, alias=None
                    ),
                ),
                "Foo",
                alias=None,
            ),
            5,
            "expected object, got 5",
        ),
        (
            RecordDecode(
                _FOO,
                "Foo",
                (
                    FieldDecode(
                        "a", "a", ScalarDecode(ScalarKind.INT), zone=ParamZone.STANDARD, alias=None
                    ),
                ),
                "Foo",
                alias=None,
            ),
            {},
            "missing field 'a'",
        ),
        (
            EnumDecode(
                _RED,
                "Color",
                (VariantDecode("Red", "Red", NominalId(999), "Red", (), alias=None),),
                "Color",
                host_agent=False,
            ),
            5,
            "expected a member of enum 'Color' (Red), got 5",
        ),
        (
            EnumDecode(
                _RED,
                "Color",
                (VariantDecode("Red", "Red", NominalId(999), "Red", (), alias=None),),
                "Color",
                host_agent=False,
            ),
            {"$case": "Red"},
            'expected a member of enum \'Color\' (Red), got {"$case": "Red"}',
        ),
        (
            EnumDecode(
                _RED,
                "Color",
                (VariantDecode("Red", "Red", NominalId(999), "Red", (), alias=None),),
                "Color",
                host_agent=False,
            ),
            "Purple",
            "expected a member of enum 'Color' (Red), got \"Purple\"",
        ),
        (
            EnumDecode(
                _FOO,
                "Shape",
                (
                    VariantDecode(
                        "Circle",
                        "Circle",
                        NominalId(999),
                        "Circle",
                        (
                            FieldDecode(
                                "r",
                                "r",
                                ScalarDecode(ScalarKind.INT),
                                zone=ParamZone.STANDARD,
                                alias=None,
                            ),
                        ),
                        alias=None,
                    ),
                ),
                "Shape",
                host_agent=False,
            ),
            {"$case": "Circle"},
            "enum member 'Circle' is missing field 'r'",
        ),
    ],
)
def test_decode_error_branches(schema, obj, message: str) -> None:
    with pytest.raises(ValueError, match=re.escape(message)):
        _decode(schema, obj)


@pytest.mark.parametrize("obj", [5, {1: 2}])
def test_decode_text_keyed_dict_rejects_a_non_object_or_non_text_key(obj: object) -> None:
    schema = DictDecode(
        DictKeyForm.OBJECT_TEXT, ScalarDecode(ScalarKind.TEXT), ScalarDecode(ScalarKind.INT)
    )
    with pytest.raises(ValueError):
        _decode(schema, obj)


def test_decode_nested_record_and_enum_success() -> None:
    rec = _decode(
        RecordDecode(
            _FOO,
            "Foo",
            (
                FieldDecode(
                    "a", "a", ScalarDecode(ScalarKind.INT), zone=ParamZone.STANDARD, alias=None
                ),
            ),
            "Foo",
            alias=None,
        ),
        {"a": 3},
    )
    assert rec == RecordValue(nominal=_FOO, fields={"a": IntValue(3)})
    enum_val = _decode(
        EnumDecode(
            _RED,
            "Color",
            (VariantDecode("Red", "Red", NominalId(999), "Color::Red", (), alias=None),),
            "Color",
            host_agent=False,
        ),
        "Red",
    )
    assert enum_val == RecordValue(nominal=NominalId(999), fields={})
    lst = _decode(ArrayDecode(ScalarDecode(ScalarKind.INT)), [1, 2])
    assert lst == ArrayValue([IntValue(1), IntValue(2)])
    dct = _decode(
        DictDecode(
            DictKeyForm.OBJECT_TEXT, ScalarDecode(ScalarKind.TEXT), ScalarDecode(ScalarKind.INT)
        ),
        {"k": 1},
    )
    assert dct == DictValue({"k": IntValue(1)})
    variant_with_field = _decode(
        EnumDecode(
            _FOO,
            "Shape",
            (
                VariantDecode(
                    "Circle",
                    "Circle",
                    NominalId(999),
                    "Shape::Circle",
                    (
                        FieldDecode(
                            "r",
                            "r",
                            ScalarDecode(ScalarKind.INT),
                            zone=ParamZone.STANDARD,
                            alias=None,
                        ),
                    ),
                    alias=None,
                ),
            ),
            "Shape",
            host_agent=False,
        ),
        {"$case": "Circle", "r": 5},
    )
    assert variant_with_field == RecordValue(nominal=NominalId(999), fields={"r": IntValue(5)})


def test_run_decode_value_conversion_failed_when_schema_permits() -> None:
    """A permissive schema that the decode walk still rejects fails the cast."""
    conversion = _decode_cast(
        source=DecodeSource.JSON,
        source_label="json",
        target_label="int",
        json_schema="{}",  # accepts anything
        decode=ScalarDecode(ScalarKind.INT),
    )
    with pytest.raises(AglCastConversion, match="integer"):
        _run(conversion, JsonValue("not-an-int"))


def test_run_decode_text_failure_surfaces_as_cast_conversion() -> None:
    """A failing conversion surfaces via AglCastConversion for its caller."""
    conversion = _decode_cast(
        source=DecodeSource.TEXT,
        source_label="text",
        target_label="int",
        json_schema='{"type": "integer"}',
        decode=ScalarDecode(ScalarKind.INT),
    )
    with pytest.raises(AglCastConversion):
        _run(conversion, TextValue("not json"))


# ---------------------------------------------------------------------------
# Validate — conversion consistency
# ---------------------------------------------------------------------------


def _convert_program(conversion: _Cast):
    from agnette.agl.ir.program import ExecutableModule, ExecutableProgram, SourceFile

    return ExecutableProgram(
        entry_module=ENTRY_ID,
        modules={ENTRY_ID: ExecutableModule(module_id=ENTRY_ID, initializers=(conversion.node,))},
        symbols={},
        nominals={},
        sources={SourceId(0): SourceFile(display_name="<test>", normalized_text=" ")},
        type_descriptors=(
            {} if conversion.descriptor is None else {_DESCRIPTOR_KEY: conversion.descriptor}
        ),
    )


def test_validate_walks_a_dict_encode_plans_key_and_value() -> None:
    """A ``DictEncode`` validates its key schema too, not only its value."""
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    conversion = _to_json(
        source_label="dict[int, text]",
        target_label="json",
        encode=DictEncode(RefEncode("missing"), ScalarEncode(ScalarKind.TEXT)),
    )
    with pytest.raises(InvalidIrError):
        validate_ir(_convert_program(conversion), deep=True)


def test_validate_rejects_to_json_with_malformed_encode_plan() -> None:
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    bad_conversions = (
        _to_json(
            source_label="Tree",
            target_label="json",
            encode=RefEncode("missing"),
        ),
        _to_json(
            source_label="Tree",
            target_label="json",
            encode=RefEncode("loop"),
            definitions=(EncodeDefinition("loop", 0, RefEncode("loop")),),
        ),
        _to_json(
            source_label="Tree",
            target_label="json",
            encode=RefEncode("same"),
            definitions=(
                EncodeDefinition("same", 0, ScalarEncode(ScalarKind.JSON)),
                EncodeDefinition("same", 0, ScalarEncode(ScalarKind.JSON)),
            ),
        ),
        # A parameter at the root, which binds none.
        _to_json(
            source_label="Perfect[int]",
            target_label="json",
            encode=TypeParameterEncode(0),
        ),
        # A parameter index past its own definition's arity.
        _to_json(
            source_label="Perfect[int]",
            target_label="json",
            encode=RefEncode("Box", (ScalarEncode(ScalarKind.JSON),)),
            definitions=(EncodeDefinition("Box", 1, TypeParameterEncode(1)),),
        ),
        # A reference whose arguments disagree with the definition's arity.
        _to_json(
            source_label="Perfect[int]",
            target_label="json",
            encode=RefEncode("Box"),
            definitions=(EncodeDefinition("Box", 1, TypeParameterEncode(0)),),
        ),
        _to_json(
            source_label="Perfect[int]",
            target_label="json",
            encode=RefEncode("Box", (ScalarEncode(ScalarKind.JSON),)),
            definitions=(EncodeDefinition("Box", -1, ScalarEncode(ScalarKind.JSON)),),
        ),
        # A definition no reference reaches.
        _to_json(
            source_label="Tree",
            target_label="json",
            encode=ScalarEncode(ScalarKind.JSON),
            definitions=(EncodeDefinition("Orphan", 0, ScalarEncode(ScalarKind.JSON)),),
        ),
    )
    for conversion in bad_conversions:
        with pytest.raises(InvalidIrError):
            validate_ir(_convert_program(conversion), deep=True)


def test_validate_rejects_to_json_encode_with_unregistered_nominal() -> None:
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    conversion = _to_json(
        source_label="Ghost",
        target_label="json",
        encode=ArrayEncode(RecordEncode(NominalId(4), ())),
    )
    with pytest.raises(InvalidIrError, match="not in program.nominals"):
        validate_ir(_convert_program(conversion), deep=True)


def test_validate_rejects_malformed_encode_nominal_shapes() -> None:
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    record = NominalId(4)
    exception = NominalId(5)
    enum = NominalId(6)
    program_nominals = {
        record: NominalDescriptor(
            record,
            ENTRY_ID,
            (),
            "Record",
            NominalKind.RECORD,
            ("field",),
            field_json_names=("field",),
        ),
        exception: NominalDescriptor(
            exception,
            ENTRY_ID,
            (),
            "Exception",
            NominalKind.EXCEPTION,
            ("field",),
            field_json_names=("field",),
        ),
        enum: NominalDescriptor(
            enum,
            ENTRY_ID,
            (),
            "Enum",
            NominalKind.ENUM,
            variants=(VariantDescriptor("Good", ("field",), record, "Good", ("field",)),),
        ),
    }
    bad_encodes = (
        RecordEncode(exception, (FieldEncode("field", "field", ScalarEncode(ScalarKind.JSON)),)),
        ExceptionEncode(record),
        EnumEncode(record, ()),
        EnumEncode(enum, ()),
        EnumEncode(
            enum,
            (
                VariantEncode(
                    "Bad",
                    "Bad",
                    record,
                    (FieldEncode("field", "field", ScalarEncode(ScalarKind.JSON)),),
                ),
            ),
        ),
        RecordEncode(record, ()),
    )
    for encode in bad_encodes:
        conversion = _to_json(
            source_label="Bad",
            target_label="json",
            encode=encode,
        )
        program = _convert_program(conversion)
        program.nominals.update(program_nominals)
        program.exception_field_encodes[exception] = (
            ExceptionFieldEncode("field", "field", EncodePlan(ScalarEncode(ScalarKind.JSON))),
        )
        with pytest.raises(InvalidIrError):
            validate_ir(program, deep=True)


def test_validate_rejects_encode_variant_whose_json_name_disagrees_with_enum_nominal() -> None:
    """An encode variant's ``json_name`` must match its enum nominal's variant descriptor.

    ``name`` and ``nominal`` agree with the descriptor here, isolating the
    ``json_name`` clause from the other three equality checks in the same
    ``or``.
    """
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    enum = NominalId(10)
    member = NominalId(11)
    conversion = _to_json(
        source_label="Color",
        target_label="json",
        encode=EnumEncode(enum, (VariantEncode("Red", "wrong", member, ()),)),
    )
    program = _convert_program(conversion)
    program.nominals.update(
        {
            enum: NominalDescriptor(
                enum,
                ENTRY_ID,
                (),
                "Color",
                NominalKind.ENUM,
                variants=(VariantDescriptor("Red", (), member, "red", ()),),
            ),
            member: NominalDescriptor(member, ENTRY_ID, ("Color",), "Red", NominalKind.RECORD),
        }
    )

    with pytest.raises(InvalidIrError):
        validate_ir(program, deep=True)


def test_validate_rejects_record_encode_for_non_record_nominal() -> None:
    """A ``RecordEncode`` must name a nominal whose descriptor is a RECORD."""
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    nominal = NominalId(10)
    conversion = _to_json(source_label="Bad", target_label="json", encode=RecordEncode(nominal, ()))
    program = _convert_program(conversion)
    # ENUM (rather than EXCEPTION): an EXCEPTION descriptor with no registered
    # exception_field_encodes entry would raise independently of the
    # RecordEncode kind check this test targets, passing vacuously.
    program.nominals[nominal] = NominalDescriptor(
        nominal, ENTRY_ID, (), "Bad", NominalKind.ENUM, variants=()
    )
    with pytest.raises(InvalidIrError):
        validate_ir(program, deep=True)


def test_validate_rejects_exception_encode_for_non_exception_nominal() -> None:
    """An ``ExceptionEncode`` must name a nominal whose descriptor is an EXCEPTION."""
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    nominal = NominalId(10)
    conversion = _to_json(source_label="Bad", target_label="json", encode=ExceptionEncode(nominal))
    program = _convert_program(conversion)
    program.nominals[nominal] = NominalDescriptor(
        nominal,
        ENTRY_ID,
        (),
        "Bad",
        NominalKind.RECORD,
        (),
        (),
    )
    with pytest.raises(InvalidIrError):
        validate_ir(program, deep=True)


def test_validate_rejects_enum_encode_for_non_enum_nominal() -> None:
    """An ``EnumEncode`` must name a nominal whose descriptor is an ENUM."""
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    nominal = NominalId(10)
    conversion = _to_json(source_label="Bad", target_label="json", encode=EnumEncode(nominal, ()))
    program = _convert_program(conversion)
    program.nominals[nominal] = NominalDescriptor(
        nominal,
        ENTRY_ID,
        (),
        "Bad",
        NominalKind.RECORD,
        (),
        (),
    )
    with pytest.raises(InvalidIrError):
        validate_ir(program, deep=True)


def test_validate_rejects_enum_encode_variant_count_disagreeing_with_enum_nominal() -> None:
    """An ``EnumEncode``'s variant count must match its enum nominal's own variant count."""
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    enum = NominalId(10)
    member = NominalId(11)
    conversion = _to_json(
        source_label="Color",
        target_label="json",
        encode=EnumEncode(enum, (VariantEncode("Red", "Red", member, ()),)),
    )
    program = _convert_program(conversion)
    program.nominals[enum] = NominalDescriptor(
        enum, ENTRY_ID, (), "Color", NominalKind.ENUM, variants=()
    )
    with pytest.raises(InvalidIrError):
        validate_ir(program, deep=True)


def test_validate_rejects_record_descriptor_field_json_names_length_mismatch() -> None:
    """A RECORD descriptor needs exactly one JSON name per declared field."""
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    nominal = NominalId(10)
    program = _convert_program(
        _simple(ConversionStrategy.NOOP, source_label="int", target_label="int")
    )
    program.nominals[nominal] = NominalDescriptor(
        nominal,
        ENTRY_ID,
        (),
        "Pair",
        NominalKind.RECORD,
        ("a", "b"),
        ("a",),
    )
    with pytest.raises(InvalidIrError):
        validate_ir(program, deep=True)


def test_validate_rejects_exception_descriptor_field_json_names_length_mismatch() -> None:
    """An EXCEPTION descriptor needs exactly one JSON name per declared field.

    Its own field encodes agree with ``fields`` so this isolates the
    ``field_json_names`` length invariant from the separate "every exception
    nominal has field encodes" check.
    """
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    nominal = NominalId(10)
    program = _convert_program(
        _simple(ConversionStrategy.NOOP, source_label="int", target_label="int")
    )
    program.nominals[nominal] = NominalDescriptor(
        nominal,
        ENTRY_ID,
        (),
        "Pair",
        NominalKind.EXCEPTION,
        ("a", "b"),
        ("a",),
    )
    program.exception_field_encodes[nominal] = (
        ExceptionFieldEncode("a", "a", EncodePlan(ScalarEncode(ScalarKind.JSON))),
        ExceptionFieldEncode("b", "b", EncodePlan(ScalarEncode(ScalarKind.JSON))),
    )
    with pytest.raises(InvalidIrError):
        validate_ir(program, deep=True)


def test_validate_rejects_enum_descriptor_with_nonempty_field_json_names() -> None:
    """An ENUM descriptor stores fields per-variant, never its own ``field_json_names``."""
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    enum = NominalId(10)
    program = _convert_program(
        _simple(ConversionStrategy.NOOP, source_label="int", target_label="int")
    )
    program.nominals[enum] = NominalDescriptor(
        enum, ENTRY_ID, (), "Enum", NominalKind.ENUM, field_json_names=("x",)
    )
    with pytest.raises(InvalidIrError):
        validate_ir(program, deep=True)


def test_validate_rejects_enum_variant_field_json_names_disagreeing_with_member_descriptor() -> (
    None
):
    """A ``VariantDescriptor.field_json_names`` must match its member's own descriptor.

    ``fields`` agrees between the variant and the member here, isolating the
    ``field_json_names`` half of the table-consistency check.
    """
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    enum = NominalId(10)
    member = NominalId(11)
    program = _convert_program(
        _simple(ConversionStrategy.NOOP, source_label="int", target_label="int")
    )
    program.nominals.update(
        {
            enum: NominalDescriptor(
                enum,
                ENTRY_ID,
                (),
                "Color",
                NominalKind.ENUM,
                variants=(VariantDescriptor("Red", ("value",), member, "Red", ("wrong",)),),
            ),
            member: NominalDescriptor(
                member,
                ENTRY_ID,
                ("Color",),
                "Red",
                NominalKind.RECORD,
                ("value",),
                ("value",),
            ),
        }
    )
    with pytest.raises(InvalidIrError):
        validate_ir(program, deep=True)


def test_validate_rejects_record_encode_field_whose_json_name_disagrees_with_descriptor() -> None:
    """A ``RecordEncode`` field must match its descriptor's JSON name, not only its name."""
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    record = NominalId(10)
    conversion = _to_json(
        source_label="Record",
        target_label="json",
        encode=RecordEncode(record, (FieldEncode("value", "wrong", ScalarEncode(ScalarKind.INT)),)),
    )
    program = _convert_program(conversion)
    program.nominals[record] = NominalDescriptor(
        record,
        ENTRY_ID,
        (),
        "Record",
        NominalKind.RECORD,
        ("value",),
        ("value",),
    )
    with pytest.raises(InvalidIrError):
        validate_ir(program, deep=True)


def test_validate_rejects_record_decode_field_whose_json_name_disagrees_with_descriptor() -> None:
    """A ``RecordDecode`` field must match its descriptor's JSON name, not only its name."""
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    record = NominalId(10)
    conversion = _decode_cast(
        source=DecodeSource.JSON,
        source_label="json",
        target_label="Record",
        json_schema="{}",
        decode=RecordDecode(
            record,
            "Record",
            (
                FieldDecode(
                    "value",
                    "wrong",
                    ScalarDecode(ScalarKind.INT),
                    zone=ParamZone.STANDARD,
                    alias=None,
                ),
            ),
            "Record",
            alias=None,
        ),
    )
    program = _convert_program(conversion)
    program.nominals[record] = NominalDescriptor(
        record,
        ENTRY_ID,
        (),
        "Record",
        NominalKind.RECORD,
        ("value",),
        ("value",),
    )
    with pytest.raises(InvalidIrError):
        validate_ir(program, deep=True)


def test_validate_rejects_enum_encode_variant_field_whose_json_name_disagrees_with_member() -> None:
    """An ``EnumEncode`` variant field's JSON name is checked against the member's descriptor."""
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    enum = NominalId(10)
    member = NominalId(11)
    conversion = _to_json(
        source_label="Color",
        target_label="json",
        encode=EnumEncode(
            enum,
            (
                VariantEncode(
                    "Red",
                    "Red",
                    member,
                    (FieldEncode("value", "wrong", ScalarEncode(ScalarKind.INT)),),
                ),
            ),
        ),
    )
    program = _convert_program(conversion)
    program.nominals.update(
        {
            enum: NominalDescriptor(
                enum,
                ENTRY_ID,
                (),
                "Color",
                NominalKind.ENUM,
                variants=(VariantDescriptor("Red", ("value",), member, "Red", ("value",)),),
            ),
            member: NominalDescriptor(
                member,
                ENTRY_ID,
                ("Color",),
                "Red",
                NominalKind.RECORD,
                ("value",),
                ("value",),
            ),
        }
    )
    with pytest.raises(InvalidIrError):
        validate_ir(program, deep=True)


def test_validate_rejects_enum_decode_variant_field_whose_json_name_disagrees_with_member() -> None:
    """An ``EnumDecode`` variant field's JSON name is checked against the member's descriptor."""
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    enum = NominalId(10)
    member = NominalId(11)
    variant = VariantDecode(
        "Red",
        "Red",
        member,
        "Color::Red",
        (
            FieldDecode(
                "value", "wrong", ScalarDecode(ScalarKind.INT), zone=ParamZone.STANDARD, alias=None
            ),
        ),
        alias=None,
    )
    conversion = _decode_cast(
        source=DecodeSource.JSON,
        source_label="json",
        target_label="Color",
        json_schema="{}",
        decode=EnumDecode(enum, "Color", (variant,), "Color", host_agent=False),
    )
    program = _convert_program(conversion)
    program.nominals.update(
        {
            enum: NominalDescriptor(
                enum,
                ENTRY_ID,
                (),
                "Color",
                NominalKind.ENUM,
                variants=(VariantDescriptor("Red", ("value",), member, "Red", ("value",)),),
            ),
            member: NominalDescriptor(
                member,
                ENTRY_ID,
                ("Color",),
                "Red",
                NominalKind.RECORD,
                ("value",),
                ("value",),
            ),
        }
    )
    with pytest.raises(InvalidIrError):
        validate_ir(program, deep=True)


def test_validate_rejects_exception_field_encode_whose_json_name_disagrees_with_descriptor() -> (
    None
):
    """An ``ExceptionFieldEncode``'s JSON name must match the exception descriptor's own."""
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    exception = NominalId(5)
    program = _convert_program(
        _simple(ConversionStrategy.NOOP, source_label="int", target_label="int")
    )
    program.nominals[exception] = NominalDescriptor(
        exception,
        ENTRY_ID,
        (),
        "Problem",
        NominalKind.EXCEPTION,
        ("field",),
        ("field",),
    )
    program.exception_field_encodes[exception] = (
        ExceptionFieldEncode("field", "wrong", EncodePlan(ScalarEncode(ScalarKind.JSON))),
    )
    with pytest.raises(InvalidIrError):
        validate_ir(program, deep=True)


def test_validate_accepts_exception_encode_with_field_encodes() -> None:
    from agnette.agl.ir.validate import validate_ir

    exception = NominalId(5)
    program = _convert_program(
        _to_json(source_label="Problem", target_label="json", encode=ExceptionEncode(exception))
    )
    program.nominals[exception] = NominalDescriptor(
        exception,
        ENTRY_ID,
        (),
        "Problem",
        NominalKind.EXCEPTION,
        ("field",),
        ("field",),
    )
    program.exception_field_encodes[exception] = (
        ExceptionFieldEncode("field", "field", EncodePlan(ScalarEncode(ScalarKind.JSON))),
    )

    validate_ir(program, deep=True)


def test_validate_rejects_exception_nominal_without_field_encodes() -> None:
    """Every EXCEPTION nominal needs a ``program.exception_field_encodes`` entry.

    ``field_json_names`` agrees with ``fields`` so this isolates the "lacks
    field encodes" check from the separate length invariant.
    """
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    exception = NominalId(5)
    program = _convert_program(
        _simple(ConversionStrategy.NOOP, source_label="int", target_label="int")
    )
    program.nominals[exception] = NominalDescriptor(
        exception,
        ENTRY_ID,
        (),
        "Problem",
        NominalKind.EXCEPTION,
        ("field",),
        ("field",),
    )

    with pytest.raises(InvalidIrError):
        validate_ir(program, deep=True)


def test_validate_accepts_recursive_to_json_encode_plan() -> None:
    from agnette.agl.ir.validate import validate_ir

    tree = NominalId(4)
    conversion = _to_json(
        source_label="Tree",
        target_label="json",
        encode=RefEncode("Tree"),
        definitions=(
            EncodeDefinition(
                "Tree",
                0,
                EnumEncode(
                    tree,
                    (
                        VariantEncode("Leaf", "Leaf", NominalId(5), ()),
                        VariantEncode(
                            "Node",
                            "Node",
                            NominalId(6),
                            (FieldEncode("child", "child", RefEncode("Tree")),),
                        ),
                    ),
                ),
            ),
        ),
    )
    program = _convert_program(conversion)
    program.nominals.update(
        {
            tree: NominalDescriptor(
                tree,
                ENTRY_ID,
                (),
                "Tree",
                NominalKind.ENUM,
                variants=(
                    VariantDescriptor("Leaf", (), NominalId(5), "Leaf", ()),
                    VariantDescriptor("Node", ("child",), NominalId(6), "Node", ("child",)),
                ),
            ),
            NominalId(5): NominalDescriptor(
                NominalId(5), ENTRY_ID, ("Tree",), "Leaf", NominalKind.RECORD
            ),
            NominalId(6): NominalDescriptor(
                NominalId(6),
                ENTRY_ID,
                ("Tree",),
                "Node",
                NominalKind.RECORD,
                ("child",),
                ("child",),
            ),
        }
    )
    validate_ir(program, deep=True)


def test_validate_accepts_a_parameterized_to_json_encode_plan() -> None:
    """A generic-template definition validates under its own arity, transitively."""
    from agnette.agl.ir.validate import validate_ir

    box = NominalId(4)
    inner = NominalId(5)
    conversion = _to_json(
        source_label="Box[int]",
        target_label="json",
        encode=RefEncode("Box", (ScalarEncode(ScalarKind.JSON),)),
        definitions=(
            EncodeDefinition(
                "Box",
                1,
                RecordEncode(
                    box,
                    (FieldEncode("item", "item", RefEncode("Inner", (TypeParameterEncode(0),))),),
                ),
            ),
            EncodeDefinition(
                "Inner",
                1,
                RecordEncode(inner, (FieldEncode("value", "value", TypeParameterEncode(0)),)),
            ),
        ),
    )
    program = _convert_program(conversion)
    program.nominals.update(
        {
            box: NominalDescriptor(
                box,
                ENTRY_ID,
                (),
                "Box",
                NominalKind.RECORD,
                ("item",),
                ("item",),
            ),
            inner: NominalDescriptor(
                inner,
                ENTRY_ID,
                (),
                "Inner",
                NominalKind.RECORD,
                ("value",),
                ("value",),
            ),
        }
    )
    validate_ir(program, deep=True)


def test_validate_accepts_well_formed_convert() -> None:
    from agnette.agl.ir.validate import validate_ir

    conversion = _simple(
        strategy=ConversionStrategy.RENDER_TO_TEXT, source_label="int", target_label="text"
    )
    validate_ir(_convert_program(conversion), deep=True)  # no exception


def test_run_error_encodes_attached_nominal_plan() -> None:
    """Host-error fields use their attached static plan to encode a nested payload."""
    from agnette.agl.ir.contracts import EncodePlan, ExceptionFieldEncode
    from agnette.agl.program_host import exception_value_to_run_error
    from agnette.agl.semantics.values import ExceptionValue

    agent = NominalId(4)
    command = NominalId(5)
    exc_nominal = NominalId(3)
    plan = EncodePlan(
        EnumEncode(
            agent,
            (
                VariantEncode(
                    "AgentCommand",
                    "AgentCommand",
                    command,
                    (FieldEncode("command", "command", ScalarEncode(ScalarKind.TEXT)),),
                ),
            ),
        )
    )
    error = exception_value_to_run_error(
        ExceptionValue(
            nominal=exc_nominal,
            fields={
                "message": TextValue("failed"),
                "agent": RecordValue(command, {"command": TextValue("worker")}),
            },
        ),
        nominals={
            exc_nominal: NominalDescriptor(
                exc_nominal, ENTRY_ID, (), "AgentCallError", NominalKind.EXCEPTION
            )
        },
        exception_field_encodes={
            NominalId(3): (
                ExceptionFieldEncode(
                    "message", "message", EncodePlan(ScalarEncode(ScalarKind.TEXT))
                ),
                ExceptionFieldEncode("agent", "agent-payload", plan),
            )
        },
    )

    assert error.fields["agent-payload"] == {"$case": "AgentCommand", "command": "worker"}
    assert "agent" not in error.fields


def test_run_error_untyped_walk_names_enum_dict_keys() -> None:
    """A field with no static plan still tells its enum-keyed dict's entries apart.

    ``colors: dict[Color, Option[() -> int]]`` has no JSON form (its value type
    holds a function), so this field is reported through the untyped
    ``value_to_json_obj`` walk rather than a compiled plan. That walk must
    still name each fieldless enum member's own ``$case`` -- its EFFECTIVE
    JSON tag (``@json-name`` ?? ``@name`` ?? declared name), the same tag a
    typed encoding of the same enum would select, or ``Red``/``Blue`` both
    degrade to ``{}`` and their entries become indistinguishable.
    """
    from agnette.agl.ir.contracts import ExceptionFieldEncode
    from agnette.agl.program_host import exception_value_to_run_error

    exc_nominal = NominalId(10)
    color_nominal = NominalId(11)
    red_nominal = NominalId(12)
    blue_nominal = NominalId(13)
    colors = DictValue()
    colors.insert(RecordValue(red_nominal), IntValue(1))
    colors.insert(RecordValue(blue_nominal), IntValue(2))

    error = exception_value_to_run_error(
        ExceptionValue(
            nominal=exc_nominal,
            fields={"message": TextValue("boom"), "colors": colors},
        ),
        nominals={
            exc_nominal: NominalDescriptor(
                exc_nominal,
                ENTRY_ID,
                (),
                "Boom",
                NominalKind.EXCEPTION,
                fields=("message", "colors"),
                field_json_names=("message", "colors"),
            ),
            color_nominal: NominalDescriptor(
                color_nominal,
                ENTRY_ID,
                (),
                "Color",
                NominalKind.ENUM,
                variants=(
                    VariantDescriptor("Red", (), red_nominal, "Red", ()),
                    VariantDescriptor("Blue", (), blue_nominal, "bleu", ()),
                ),
            ),
            red_nominal: NominalDescriptor(
                red_nominal, ENTRY_ID, ("Color",), "Red", NominalKind.RECORD
            ),
            blue_nominal: NominalDescriptor(
                blue_nominal, ENTRY_ID, ("Color",), "Blue", NominalKind.RECORD
            ),
        },
        exception_field_encodes={
            exc_nominal: (
                ExceptionFieldEncode(
                    "message", "message", EncodePlan(ScalarEncode(ScalarKind.TEXT))
                ),
                ExceptionFieldEncode("colors", "colors", None),
            )
        },
    )

    entries = error.fields["colors"]
    assert isinstance(entries, list)
    tags = {entry["key"]["$case"] for entry in entries}
    assert tags == {"Red", "bleu"}


@pytest.mark.parametrize(
    "descriptor",
    (None, NominalDescriptor(NominalId(1), ENTRY_ID, (), "NotAnException", NominalKind.RECORD)),
)
def test_validate_rejects_exception_field_encodes_for_non_exception_nominal(
    descriptor: NominalDescriptor | None,
) -> None:
    """Exception encoding provenance must name a linked exception nominal."""
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    program = _convert_program(
        _simple(ConversionStrategy.NOOP, source_label="int", target_label="int")
    )
    nominal = NominalId(1)
    program.exception_field_encodes[nominal] = ()
    if descriptor is not None:
        program.nominals[nominal] = descriptor

    with pytest.raises(InvalidIrError):
        validate_ir(program, deep=True)


def test_validate_rejects_invalid_exception_field_encode_metadata() -> None:
    """Exception provenance names real fields, agreeing/non-duplicate JSON names, well-formed plans.

    A duplicate field name is not checked directly: it necessarily duplicates
    that one field's single descriptor-declared JSON name too, so it always
    trips the JSON-name-agreement or duplicate-JSON-name case below instead.
    Each case's ``field_json_names`` agrees with its own descriptor wherever the
    case is not itself testing JSON-name agreement, so every case is isolated to
    the one clause it names.
    """
    from agnette.agl.ir.contracts import EncodePlan, ExceptionFieldEncode
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    nominal = NominalId(1)
    fields = ("message", "choice")
    descriptor = NominalDescriptor(
        nominal,
        ENTRY_ID,
        (),
        "Problem",
        NominalKind.EXCEPTION,
        fields,
        fields,
    )
    # Both fields share one descriptor-declared JSON name, isolating the
    # duplicate-JSON-name check from the "agrees with descriptor" check above it.
    collapsed_descriptor = NominalDescriptor(
        nominal,
        ENTRY_ID,
        (),
        "Problem",
        NominalKind.EXCEPTION,
        fields,
        ("same", "same"),
    )
    json_scalar = EncodePlan(ScalarEncode(ScalarKind.JSON))
    text_scalar = EncodePlan(ScalarEncode(ScalarKind.TEXT))
    bad_cases = (
        (descriptor, (ExceptionFieldEncode("missing", "missing", json_scalar),)),
        (descriptor, (ExceptionFieldEncode("choice", "choice", EncodePlan(RefEncode("missing"))),)),
        # Covers "message" but omits the descriptor's other field "choice" entirely.
        (descriptor, (ExceptionFieldEncode("message", "message", text_scalar),)),
        # Distinct fields collapsed onto the same descriptor-declared JSON name.
        (
            collapsed_descriptor,
            (
                ExceptionFieldEncode("message", "same", text_scalar),
                ExceptionFieldEncode("choice", "same", json_scalar),
            ),
        ),
    )
    for case_descriptor, field_encodes in bad_cases:
        program = _convert_program(
            _simple(ConversionStrategy.NOOP, source_label="int", target_label="int")
        )
        program.nominals[nominal] = case_descriptor
        program.exception_field_encodes[nominal] = field_encodes
        with pytest.raises(InvalidIrError):
            validate_ir(program, deep=True)


def test_validate_rejects_decode_with_unregistered_nominal() -> None:
    """Deep validate rejects a decode schema referencing a nominal not in program.nominals."""
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    conversion = _decode_cast(
        source=DecodeSource.JSON,
        source_label="json",
        target_label="Ghost",
        json_schema="{}",
        decode=ArrayDecode(
            RecordDecode(NominalId(4), "Ghost", (), "Ghost", alias=None),
        ),
    )
    with pytest.raises(InvalidIrError, match="not in program.nominals"):
        validate_ir(_convert_program(conversion), deep=True)


@pytest.mark.parametrize(
    ("decode", "descriptor", "error"),
    (
        (
            RecordDecode(NominalId(10), "Tree", (), "Tree", alias=None),
            NominalDescriptor(NominalId(10), ENTRY_ID, (), "Tree", NominalKind.ENUM),
            "non-record nominal",
        ),
        (
            RecordDecode(
                NominalId(10),
                "Record",
                (
                    FieldDecode(
                        "wrong",
                        "wrong",
                        ScalarDecode(ScalarKind.INT),
                        zone=ParamZone.STANDARD,
                        alias=None,
                    ),
                ),
                "Record",
                alias=None,
            ),
            NominalDescriptor(
                NominalId(10),
                ENTRY_ID,
                (),
                "Record",
                NominalKind.RECORD,
                ("value",),
                ("value",),
            ),
            "fields disagree",
        ),
        (
            RecordDecode(
                NominalId(10),
                "Wrong",
                (
                    FieldDecode(
                        "value",
                        "value",
                        ScalarDecode(ScalarKind.INT),
                        zone=ParamZone.STANDARD,
                        alias=None,
                    ),
                ),
                "Wrong",
                alias=None,
            ),
            NominalDescriptor(
                NominalId(10),
                ENTRY_ID,
                (),
                "Record",
                NominalKind.RECORD,
                ("value",),
                ("value",),
            ),
            "display name disagrees",
        ),
        (
            RecordDecode(
                NominalId(10),
                "Record",
                (
                    FieldDecode(
                        "value",
                        "value",
                        ScalarDecode(ScalarKind.INT),
                        zone=ParamZone.STANDARD,
                        alias=None,
                    ),
                ),
                "Wrong",
                alias=None,
            ),
            NominalDescriptor(
                NominalId(10),
                ENTRY_ID,
                (),
                "Record",
                NominalKind.RECORD,
                ("value",),
                ("value",),
            ),
            "name disagrees",
        ),
    ),
)
def test_validate_rejects_record_decode_that_disagrees_with_linked_record(
    decode: RecordDecode, descriptor: NominalDescriptor, error: str
) -> None:
    """A record decode must exactly describe its linked record nominal."""
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    conversion = _decode_cast(
        source=DecodeSource.JSON,
        source_label="json",
        target_label="Record",
        json_schema="{}",
        decode=decode,
    )
    program = _convert_program(conversion)
    program.nominals[descriptor.nominal] = descriptor

    with pytest.raises(InvalidIrError, match=error):
        validate_ir(program, deep=True)


@pytest.mark.parametrize(
    "variant",
    (
        VariantDecode("Leaf", "Leaf", NominalId(12), "Tree::Leaf", (), alias=None),
        VariantDecode("Branch", "Branch", NominalId(11), "Tree::Leaf", (), alias=None),
        VariantDecode("Leaf", "Leaf", NominalId(11), "Wrong::Leaf", (), alias=None),
        VariantDecode(
            "Leaf",
            "Leaf",
            NominalId(11),
            "Tree::Leaf",
            (
                FieldDecode(
                    "value",
                    "value",
                    ScalarDecode(ScalarKind.INT),
                    zone=ParamZone.STANDARD,
                    alias=None,
                ),
            ),
            alias=None,
        ),
    ),
)
def test_validate_rejects_decode_variant_that_disagrees_with_linked_member(
    variant: VariantDecode,
) -> None:
    """A decode variant must exactly describe its linked enum member record."""
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    enum = NominalId(10)
    member = NominalId(11)
    conversion = _decode_cast(
        source=DecodeSource.JSON,
        source_label="json",
        target_label="Tree",
        json_schema="{}",
        decode=EnumDecode(enum, "Tree", (variant,), "Tree", host_agent=False),
    )
    program = _convert_program(conversion)
    program.nominals.update(
        {
            enum: NominalDescriptor(
                enum,
                ENTRY_ID,
                (),
                "Tree",
                NominalKind.ENUM,
                variants=(VariantDescriptor("Leaf", (), member, "Leaf", ()),),
            ),
            member: NominalDescriptor(member, ENTRY_ID, ("Tree",), "Leaf", NominalKind.RECORD),
        }
    )

    with pytest.raises(InvalidIrError):
        validate_ir(program, deep=True)


def test_validate_rejects_decode_variant_whose_name_disagrees_with_member_declared_name() -> None:
    """A variant's ``name`` must match its member nominal's own declared name.

    Distinct from the ``expected.name``/``display_name`` checks above: the
    member's ``declared_name`` here is crafted so its DERIVED ``display_name``
    still matches the ``VariantDecode``'s own (unrelated) ``display_name``
    field, isolating the terminal-name check from the other two.
    """
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    enum = NominalId(10)
    member = NominalId(11)
    variant = VariantDecode("Leaf", "Leaf", member, "Tree::Leaf", (), alias=None)
    conversion = _decode_cast(
        source=DecodeSource.JSON,
        source_label="json",
        target_label="Tree",
        json_schema="{}",
        decode=EnumDecode(enum, "Tree", (variant,), "Tree", host_agent=False),
    )
    program = _convert_program(conversion)
    program.nominals.update(
        {
            enum: NominalDescriptor(
                enum,
                ENTRY_ID,
                (),
                "Tree",
                NominalKind.ENUM,
                variants=(VariantDescriptor("Leaf", (), member, "Leaf", ()),),
            ),
            member: NominalDescriptor(member, ENTRY_ID, (), "Tree::Leaf", NominalKind.RECORD),
        }
    )

    with pytest.raises(InvalidIrError, match="name disagrees"):
        validate_ir(program, deep=True)


def test_validate_rejects_decode_variant_whose_json_name_disagrees_with_enum_nominal() -> None:
    """A decode variant's ``json_name`` must match its enum nominal's variant descriptor.

    ``name`` and ``nominal`` agree with the descriptor here, isolating the
    ``json_name`` clause from the other three equality checks in the same
    ``or``.
    """
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    enum = NominalId(10)
    member = NominalId(11)
    variant = VariantDecode("Red", "wrong", member, "Color::Red", (), alias=None)
    conversion = _decode_cast(
        source=DecodeSource.JSON,
        source_label="json",
        target_label="Color",
        json_schema="{}",
        decode=EnumDecode(enum, "Color", (variant,), "Color", host_agent=False),
    )
    program = _convert_program(conversion)
    program.nominals.update(
        {
            enum: NominalDescriptor(
                enum,
                ENTRY_ID,
                (),
                "Color",
                NominalKind.ENUM,
                variants=(VariantDescriptor("Red", (), member, "red", ()),),
            ),
            member: NominalDescriptor(member, ENTRY_ID, ("Color",), "Red", NominalKind.RECORD),
        }
    )

    with pytest.raises(InvalidIrError):
        validate_ir(program, deep=True)


def _default_expr():
    from agnette.agl.ir.ids import Location, SourceId
    from agnette.agl.ir.nodes import IrConstInt

    loc = Location(source_id=SourceId(0), start_offset=0, end_offset=1, start_line=1, start_col=0)
    return IrConstInt(loc, 0)


def test_validate_accepts_record_decode_field_default_index_matching_declared_default() -> None:
    """A FieldDecode.default_index matching the nominal's own defaulted position passes."""
    from agnette.agl.ir.validate import validate_ir

    conversion = _decode_cast(
        source=DecodeSource.JSON,
        source_label="json",
        target_label="Record",
        json_schema="{}",
        decode=RecordDecode(
            NominalId(10),
            "Record",
            (
                FieldDecode(
                    "value",
                    "value",
                    ScalarDecode(ScalarKind.INT),
                    zone=ParamZone.STANDARD,
                    alias=None,
                    default_index=0,
                ),
            ),
            "Record",
            alias=None,
        ),
    )
    program = _convert_program(conversion)
    program.nominals[NominalId(10)] = NominalDescriptor(
        NominalId(10),
        ENTRY_ID,
        (),
        "Record",
        NominalKind.RECORD,
        ("value",),
        field_defaults=(_default_expr(),),
        field_json_names=("value",),
    )
    validate_ir(program, deep=True)  # no exception


def test_validate_rejects_record_decode_field_default_index_out_of_position() -> None:
    """A FieldDecode.default_index that disagrees with the field's own position is rejected."""
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    conversion = _decode_cast(
        source=DecodeSource.JSON,
        source_label="json",
        target_label="Record",
        json_schema="{}",
        decode=RecordDecode(
            NominalId(10),
            "Record",
            (
                FieldDecode(
                    "value",
                    "value",
                    ScalarDecode(ScalarKind.INT),
                    zone=ParamZone.STANDARD,
                    alias=None,
                    default_index=99,
                ),
            ),
            "Record",
            alias=None,
        ),
    )
    program = _convert_program(conversion)
    program.nominals[NominalId(10)] = NominalDescriptor(
        NominalId(10),
        ENTRY_ID,
        (),
        "Record",
        NominalKind.RECORD,
        ("value",),
        field_defaults=(_default_expr(),),
        field_json_names=("value",),
    )
    with pytest.raises(InvalidIrError, match="default_index"):
        validate_ir(program, deep=True)


def test_validate_rejects_record_decode_default_index_for_field_with_no_declared_default() -> None:
    """A FieldDecode.default_index set where the nominal declares no default is rejected."""
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    conversion = _decode_cast(
        source=DecodeSource.JSON,
        source_label="json",
        target_label="Record",
        json_schema="{}",
        decode=RecordDecode(
            NominalId(10),
            "Record",
            (
                FieldDecode(
                    "value",
                    "value",
                    ScalarDecode(ScalarKind.INT),
                    zone=ParamZone.STANDARD,
                    alias=None,
                    default_index=0,
                ),
            ),
            "Record",
            alias=None,
        ),
    )
    program = _convert_program(conversion)
    program.nominals[NominalId(10)] = NominalDescriptor(
        NominalId(10),
        ENTRY_ID,
        (),
        "Record",
        NominalKind.RECORD,
        ("value",),
        field_defaults=(None,),
        field_json_names=("value",),
    )
    with pytest.raises(InvalidIrError, match="no default"):
        validate_ir(program, deep=True)


def test_validate_rejects_enum_variant_decode_default_index_for_field_with_no_default() -> None:
    """The same ``default_index`` invariant holds for an enum-variant field."""
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    enum = NominalId(10)
    member = NominalId(11)
    variant = VariantDecode(
        "Leaf",
        "Leaf",
        member,
        "Tree::Leaf",
        (
            FieldDecode(
                "value",
                "value",
                ScalarDecode(ScalarKind.INT),
                zone=ParamZone.STANDARD,
                alias=None,
                default_index=0,
            ),
        ),
        alias=None,
    )
    conversion = _decode_cast(
        source=DecodeSource.JSON,
        source_label="json",
        target_label="Tree",
        json_schema="{}",
        decode=EnumDecode(enum, "Tree", (variant,), "Tree", host_agent=False),
    )
    program = _convert_program(conversion)
    program.nominals.update(
        {
            enum: NominalDescriptor(
                enum,
                ENTRY_ID,
                (),
                "Tree",
                NominalKind.ENUM,
                variants=(
                    VariantDescriptor(
                        "Leaf", ("value",), member, json_name="Leaf", field_json_names=("value",)
                    ),
                ),
            ),
            member: NominalDescriptor(
                member,
                ENTRY_ID,
                ("Tree",),
                "Leaf",
                NominalKind.RECORD,
                ("value",),
                field_defaults=(None,),
                field_json_names=("value",),
            ),
        }
    )
    with pytest.raises(InvalidIrError, match="no default"):
        validate_ir(program, deep=True)


@pytest.mark.parametrize(
    ("enum_descriptor", "member_descriptor", "display_name", "decode_name"),
    (
        (
            NominalDescriptor(NominalId(10), ENTRY_ID, (), "Tree", NominalKind.RECORD),
            None,
            "Tree",
            "Tree",
        ),
        (
            NominalDescriptor(
                NominalId(10),
                ENTRY_ID,
                (),
                "OtherTree",
                NominalKind.ENUM,
                variants=(VariantDescriptor("Leaf", (), NominalId(11), "Leaf", ()),),
            ),
            NominalDescriptor(NominalId(11), ENTRY_ID, ("Tree",), "Leaf", NominalKind.RECORD),
            "Tree",
            "Tree",
        ),
        (
            NominalDescriptor(
                NominalId(10),
                ENTRY_ID,
                (),
                "Tree",
                NominalKind.ENUM,
                variants=(VariantDescriptor("Leaf", (), NominalId(11), "Leaf", ()),),
            ),
            NominalDescriptor(NominalId(11), ENTRY_ID, ("Tree",), "Leaf", NominalKind.RECORD),
            "Tree",
            "Wrong",
        ),
    ),
)
def test_validate_rejects_decode_with_invalid_linked_enum_metadata(
    enum_descriptor: NominalDescriptor,
    member_descriptor: NominalDescriptor | None,
    display_name: str,
    decode_name: str,
) -> None:
    """Deep validation requires the linked enum and member-record identities.

    ``decode_name`` differs from ``display_name`` only in the case that
    targets ``EnumDecode.name`` disagreeing with the enum's own
    ``declared_name`` while ``display_name`` still matches.
    """
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    enum = NominalId(10)
    member = NominalId(11)
    conversion = _decode_cast(
        source=DecodeSource.JSON,
        source_label="json",
        target_label="Tree",
        json_schema="{}",
        decode=EnumDecode(
            enum,
            display_name,
            (VariantDecode("Leaf", "Leaf", member, "Tree::Leaf", (), alias=None),),
            decode_name,
            host_agent=False,
        ),
    )
    program = _convert_program(conversion)
    program.nominals[enum] = enum_descriptor
    if member_descriptor is not None:
        program.nominals[member] = member_descriptor

    with pytest.raises(InvalidIrError):
        validate_ir(program, deep=True)


def _tree_decode_defs() -> tuple[tuple[str, EnumDecode], ...]:
    """A self-recursive `Tree` decode $defs table (matches the recursive e2e programs)."""
    tree_body = EnumDecode(
        nominal=_TREE,
        display_name="Tree",
        name="Tree",
        host_agent=False,
        variants=(
            VariantDecode("Leaf", "Leaf", NominalId(1), "Tree::Leaf", (), alias=None),
            VariantDecode(
                "Node",
                "Node",
                NominalId(2),
                "Tree::Node",
                (
                    FieldDecode(
                        "value",
                        "value",
                        ScalarDecode(ScalarKind.INT),
                        zone=ParamZone.STANDARD,
                        alias=None,
                    ),
                    FieldDecode(
                        "left", "left", RefDecode("Tree"), zone=ParamZone.STANDARD, alias=None
                    ),
                    FieldDecode(
                        "right", "right", RefDecode("Tree"), zone=ParamZone.STANDARD, alias=None
                    ),
                ),
                alias=None,
            ),
        ),
    )
    return (("Tree", tree_body),)


def test_validate_accepts_recursive_recipe_with_matching_defs() -> None:
    """A recursive decode (RefDecode root + defs) validates when the nominal exists."""
    from agnette.agl.ir.ids import SourceId
    from agnette.agl.ir.program import (
        ExecutableModule,
        ExecutableProgram,
        NominalDescriptor,
        NominalKind,
        SourceFile,
        VariantDescriptor,
    )
    from agnette.agl.ir.validate import validate_ir

    tree_nominal = _TREE
    conversion = _decode_cast(
        source=DecodeSource.JSON,
        source_label="json",
        target_label="Tree",
        json_schema="{}",
        decode=RefDecode("Tree"),
        defs=_tree_decode_defs(),
    )
    sid = SourceId(0)
    assert conversion.descriptor is not None
    prog = ExecutableProgram(
        entry_module=ENTRY_ID,
        modules={ENTRY_ID: ExecutableModule(module_id=ENTRY_ID, initializers=(conversion.node,))},
        symbols={},
        nominals={
            tree_nominal: NominalDescriptor(
                nominal=tree_nominal,
                module_id=ENTRY_ID,
                scope_path=(),
                declared_name="Tree",
                kind=NominalKind.ENUM,
                variants=(
                    VariantDescriptor("Leaf", (), NominalId(1), "Leaf", ()),
                    VariantDescriptor(
                        "Node",
                        ("value", "left", "right"),
                        NominalId(2),
                        "Node",
                        ("value", "left", "right"),
                    ),
                ),
            ),
            NominalId(1): NominalDescriptor(
                NominalId(1), ENTRY_ID, ("Tree",), "Leaf", NominalKind.RECORD
            ),
            NominalId(2): NominalDescriptor(
                NominalId(2),
                ENTRY_ID,
                ("Tree",),
                "Node",
                NominalKind.RECORD,
                ("value", "left", "right"),
                ("value", "left", "right"),
            ),
        },
        sources={sid: SourceFile(display_name="<test>", normalized_text=" ")},
        type_descriptors={_DESCRIPTOR_KEY: conversion.descriptor},
    )
    validate_ir(prog, deep=True)  # no exception


def test_validate_rejects_refdecode_with_unknown_defs_key() -> None:
    """A RefDecode whose key has no matching defs entry → InvalidIrError."""
    from agnette.agl.ir.validate import InvalidIrError, validate_ir

    conversion = _decode_cast(
        source=DecodeSource.JSON,
        source_label="json",
        target_label="Tree",
        json_schema="{}",
        decode=RefDecode("Tree"),
        defs=(),  # missing the "Tree" entry the root RefDecode names
    )
    with pytest.raises(InvalidIrError, match=r"unknown \$defs key"):
        validate_ir(_convert_program(conversion), deep=True)


def test_run_decode_json_resolves_recursive_defs() -> None:
    """``run_decode`` resolves a ``RefDecode`` through the descriptor recipe's ``defs``."""
    conversion = _decode_cast(
        source=DecodeSource.JSON,
        source_label="json",
        target_label="Tree",
        json_schema="{}",  # permissive: exercises the decode walk, not schema validation
        decode=RefDecode("Tree"),
        defs=_tree_decode_defs(),
    )
    payload = {
        "$case": "Node",
        "value": 1,
        "left": {"$case": "Leaf"},
        "right": {"$case": "Leaf"},
    }
    result = _run(conversion, JsonValue(payload))
    assert isinstance(result, RecordValue)
    assert result.nominal == NominalId(2)  # the "Node" record, per _tree_decode_defs
    assert result.fields["value"] == IntValue(1)


def test_decode_node_is_hashable() -> None:
    """An ``IrDecode`` is hashable like every other IR node."""
    conversion = _decode_cast(
        source=DecodeSource.JSON,
        source_label="json",
        target_label="int",
        json_schema='{"type": "integer"}',
        decode=ScalarDecode(ScalarKind.INT),
    )
    assert len({conversion.node, conversion.node}) == 1


_HOST_SPELLED = """\
enum Color
  | @json-name("rouge")
    Red
  | Green

"""


def test_a_program_does_not_parse_the_spellings_only_a_host_accepts() -> None:
    """A bare JSON name of a plain enum and an agent command are readings of host text alone."""
    source = f"""\
{_HOST_SPELLED}def accepts[T]{{Parse[T]}}(source: text) -> bool =
  case try-parse::[T](source) of
    | Ok(_) => true
    | Err(_) => false

let name = accepts::[Color]("Red")
let json-text = accepts::[Color]("\\"rouge\\"")
let bare-json-name = accepts::[Color]("rouge")
let shorthand = accepts::[Agent]("claude")
let command = accepts::[Agent]("some-command --flag")
"""
    values = evaluate_ir(source)

    assert values["name"] == values["json-text"] == values["shorthand"] == BoolValue(True)
    assert values["bare-json-name"] == values["command"] == BoolValue(False)


@pytest.mark.parametrize(("target", "text"), [("Color", "rouge"), ("Agent", "some-command --flag")])
def test_parse_at_a_known_type_rejects_the_spellings_only_a_host_accepts(
    target: str, text: str
) -> None:
    error = evaluate_ir_raises(f'{_HOST_SPELLED}let read: {target} = parse("{text}")\n')

    assert error.type_name == "ValueParseError"
