"""Casts classified over type terms, and the nominal facts they read."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from agnette.agl import artifact_serialization
from agnette.agl.ir import type_terms
from agnette.agl.ir.cast_plans import CastAction, CastPlan, cast_plan, is_decodable
from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.type_terms import (
    AliasTerm,
    DictTerm,
    ExceptionShape,
    FunctionTerm,
    NominalFacts,
    NominalTerm,
    ParamTerm,
    TraitTerm,
    TypeTerm,
    shape_nominals,
)
from agnette.agl.modules.ids import ENTRY_ID
from agnette.agl.pipeline import PipelineDriver
from agnette.agl.semantics.shapes import ShapeBuilder
from agnette.agl.semantics.type_table import (
    TypeDef,
    TypeTable,
    cast_classification,
)
from agnette.agl.semantics.types import BottomType, CastKind, Type, UnitType
from tests._agl_helpers import run_inline_code
from tests.agl.ir_harness import _checked_program

_DECLARATIONS = """
trait Tr[A]
  def go(self) -> int
enum Color
  | Red
  | Green
enum Wide
  | Color::Red
  | Color::Green
  | Blue
enum Part
  | Color::Red
  | Black
enum Single
  | Only
record P
  x: int
record VP
  var x: int
record Pair[A, B]
  a: A
  b: B
record Box[T]
  v: T
record Ph[T]
  v: int
@opaque
record Handle
record HasFn
  f: int -> int
record KBox[K]
  d: dict[K, int]
record KBox2[K]
  d: KBox[K]
record Tree[T]
  v: T
  kids: array[Tree[T]]
record Grow[T]
  v: T
  next: Option[Grow[array[T]]]
record HasGrow
  g: Grow[int]
enum Sh[T]
  | Leaf
  | Node(v: T)
exception E1 extends Exception
  f: int
exception E2 extends E1
  g: text
exception E3 extends Exception
  h: unit
"""

_TYPES = (
    "text",
    "int",
    "decimal",
    "bool",
    "json",
    "unit",
    "int -> int",
    "Tr[int]",
    "array[int]",
    "array[unit]",
    "array[decimal]",
    "dict[text, int]",
    "dict[P, int]",
    "dict[VP, int]",
    "dict[array[int], int]",
    "Color",
    "Color::Red",
    "Color::Green",
    "Wide",
    "Part",
    "Single",
    "Single::Only",
    "P",
    "VP",
    "Box[int]",
    "Pair[int, int]",
    "Box[text]",
    "Box[int -> int]",
    "Ph[int]",
    "Ph[int -> int]",
    "Handle",
    "HasFn",
    "KBox[int]",
    "KBox[VP]",
    "KBox2[P]",
    "KBox2[VP]",
    "Tree[int]",
    "Tree[unit]",
    "Grow[int]",
    "HasGrow",
    "Sh[int]",
    "Sh::Node[int]",
    "Sh::Leaf",
    "Exception",
    "E1",
    "E2",
    "E3",
)

_OPEN_TYPES = ("T", "array[T]", "Box[T]", "Ph[T]", "Sh[T]", "Sh::Node[T]", "Sh::Leaf", "Color")


@dataclass(frozen=True)
class _Matrix:
    table: TypeTable
    types: dict[str, Type]
    open_types: dict[str, Type]

    def builder(self) -> ShapeBuilder:
        return ShapeBuilder(self.table)

    def term(self, name: str) -> TypeTerm:
        return self.builder().term(self.types[name])

    def nominal(self, name: str) -> NominalId:
        term = self.term(name)
        assert isinstance(term, NominalTerm)
        return term.nominal


@pytest.fixture(scope="module")
def matrix() -> _Matrix:
    functions = "".join(f"def p{i}(x: {t}) -> unit = ()\n" for i, t in enumerate(_TYPES))
    params = ", ".join(f"o{i}: {t}" for i, t in enumerate(_OPEN_TYPES))
    checked = _checked_program(
        f"{_DECLARATIONS}{functions}def q[T]({params}) -> unit = ()\n"
        "program def main() -> unit = ()\n"
    )
    module = next(m for m in checked.modules.values() if "p0" in m.function_signatures)
    signatures = module.function_signatures
    return _Matrix(
        module.type_env.type_table,
        {name: signatures[f"p{i}"].params[0].type for i, name in enumerate(_TYPES)},
        {name: param.type for name, param in zip(_OPEN_TYPES, signatures["q"].params)},
    )


def test_cast_identity_compares_display_terms_and_arities(matrix: _Matrix) -> None:
    world = matrix.builder().world
    integer = matrix.term("int")
    decimal = matrix.term("decimal")
    trait = TraitTerm(NominalId(100), "Tr", (integer,))
    alias = AliasTerm("Alias", (integer,), ParamTerm(0))
    pairs = [
        (trait, TraitTerm(NominalId(100), "Tr", (integer,)), CastAction.KEEP),
        (trait, TraitTerm(NominalId(101), "Tr", (integer,)), CastAction.NONE),
        (trait, TraitTerm(NominalId(100), "Other", (integer,)), CastAction.NONE),
        (trait, TraitTerm(NominalId(100), "Tr", ()), CastAction.NONE),
        (alias, AliasTerm("Alias", (integer,), ParamTerm(0)), CastAction.KEEP),
        (alias, AliasTerm("Other", (integer,), ParamTerm(0)), CastAction.NONE),
        (alias, AliasTerm("Alias", (integer,), decimal), CastAction.NONE),
    ]
    for source, target, action in pairs:
        assert cast_plan(source, target, world).action is action


def test_identity_cast_checks_shared_type_terms_once(
    matrix: _Matrix, monkeypatch: pytest.MonkeyPatch
) -> None:
    left = right = matrix.term("int")
    pair = matrix.nominal("Pair[int, int]")
    for _ in range(12):
        left = NominalTerm(pair, (left, left))
        right = NominalTerm(pair, (right, right))
    visits = 0
    original = NominalTerm.__eq__

    def counted(self: NominalTerm, other: object) -> bool:
        nonlocal visits
        visits += 1
        return original(self, other)

    monkeypatch.setattr(NominalTerm, "__eq__", counted)
    assert cast_plan(left, right, matrix.builder().world).action is CastAction.KEEP
    assert visits < 100


def test_json_cast_checks_shared_type_terms_once(
    matrix: _Matrix, monkeypatch: pytest.MonkeyPatch
) -> None:
    term = matrix.term("int")
    for _ in range(12):
        term = FunctionTerm((term,), term)
    visits = 0
    children = type_terms.term_children

    def counted(node: TypeTerm) -> tuple[TypeTerm, ...]:
        nonlocal visits
        visits += 1
        return children(node)

    monkeypatch.setattr(type_terms, "term_children", counted)
    assert cast_plan(term, matrix.term("json"), matrix.builder().world).action is CastAction.NONE
    assert visits < 100


def test_rejecting_a_json_cast_of_a_type_repeating_its_arguments_completes() -> None:
    """The deepest alias expands to 2**60 arguments: checking each one would never end."""
    depth = 60
    aliases = "\n".join(
        f"type A{i} = Pair[A{i - 1}, A{i - 1}]" if i else "type A0 = int" for i in range(depth + 1)
    )
    source = f"""\
record Pair[A, B]
  left: A
  right: B
{aliases}
def encoded(x: Pair[A{depth}, (int) -> int]) -> json = x as json
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source, check_only=True)

    assert not result.ok
    assert [diagnostic.line for diagnostic in result.diagnostics] == [source.count("\n")]


def test_shared_dictionary_key_is_encodable_and_decodable(matrix: _Matrix) -> None:
    key = matrix.term("P")
    value = matrix.term("int")
    term = NominalTerm(
        matrix.nominal("Pair[int, int]"),
        (DictTerm(key, value), DictTerm(key, value)),
    )
    builder = matrix.builder()
    builder.term(matrix.types["Pair[int, int]"])
    builder.term(matrix.types["P"])
    assert cast_plan(term, matrix.term("json"), builder.world).action is CastAction.ENCODE
    assert is_decodable(term, builder.world)


_NOOP = CastKind.TOTAL_NOOP
_RENDER = CastKind.TOTAL_RENDER
_JSON = CastKind.TOTAL_JSON
_UP = CastKind.IDENTITY_UPCAST
_DOWN = CastKind.NOMINAL_DOWNCAST
_FALLIBLE = CastKind.FALLIBLE
_ERROR = CastKind.STATIC_ERROR

_CASTS = (
    ("int", "int", _NOOP),
    ("int", "decimal", _NOOP),
    ("decimal", "int", _FALLIBLE),
    ("bool", "int", _ERROR),
    ("int", "bool", _ERROR),
    ("int", "text", _RENDER),
    ("int", "json", _JSON),
    ("text", "json", _JSON),
    ("json", "json", _NOOP),
    ("json", "text", _RENDER),
    ("text", "int", _FALLIBLE),
    ("json", "array[int]", _FALLIBLE),
    ("text", "HasFn", _FALLIBLE),
    ("text", "Handle", _FALLIBLE),
    ("text", "Exception", _ERROR),
    ("json", "E1", _ERROR),
    ("int", "E1", _ERROR),
    ("array[int]", "array[decimal]", _ERROR),
    ("array[int]", "int", _ERROR),
    # Non-data.
    ("unit", "unit", _ERROR),
    ("unit", "text", _ERROR),
    ("text", "unit", _ERROR),
    ("json", "int -> int", _ERROR),
    ("int -> int", "text", _ERROR),
    ("int -> int", "int -> int", _ERROR),
    ("Tr[int]", "text", _ERROR),
    ("text", "Tr[int]", _ERROR),
    ("array[unit]", "text", _RENDER),
    ("array[unit]", "json", _ERROR),
    ("Box[int -> int]", "text", _RENDER),
    ("Box[int -> int]", "json", _ERROR),
    ("HasFn", "json", _ERROR),
    ("Handle", "json", _ERROR),
    ("Tree[int]", "json", _JSON),
    ("Tree[unit]", "json", _ERROR),
    ("Grow[int]", "json", _JSON),
    ("Box[int]", "json", _JSON),
    ("E1", "json", _JSON),
    ("E3", "json", _ERROR),
    # Dict keys.
    ("dict[text, int]", "json", _JSON),
    ("dict[P, int]", "json", _JSON),
    ("dict[VP, int]", "json", _ERROR),
    ("dict[array[int], int]", "json", _ERROR),
    ("KBox[int]", "json", _JSON),
    ("KBox[VP]", "json", _ERROR),
    ("KBox2[P]", "json", _JSON),
    ("KBox2[VP]", "json", _ERROR),
    # Phantom arguments keep types apart but never obstruct.
    ("Ph[int -> int]", "json", _JSON),
    ("Ph[int]", "Ph[int -> int]", _ERROR),
    ("Box[int]", "Box[text]", _ERROR),
    ("P", "VP", _ERROR),
    # Enum membership.
    ("Color::Red", "Color", _UP),
    ("Color::Red", "Wide", _UP),
    ("Color::Red", "Part", _UP),
    ("P", "Color", _ERROR),
    ("Color", "Wide", _NOOP),
    ("Wide", "Color", _DOWN),
    ("Color", "Part", _DOWN),
    ("Color", "Sh[int]", _ERROR),
    ("Color", "Color::Red", _DOWN),
    ("Color", "P", _ERROR),
    ("Single", "Single::Only", _DOWN),
    ("Single::Only", "Single", _UP),
    ("Sh::Node[int]", "Sh[int]", _UP),
    ("Sh::Leaf", "Sh[int]", _UP),
    ("Sh[int]", "Sh::Node[int]", _DOWN),
    ("Color", "array[int]", _ERROR),
    # Exceptions.
    ("E1", "E1", _NOOP),
    ("E2", "E1", _UP),
    ("E2", "Exception", _UP),
    ("E1", "E2", _DOWN),
    ("Exception", "E2", _DOWN),
    ("E1", "E3", _ERROR),
    ("E1", "P", _ERROR),
    ("P", "E1", _ERROR),
    ("Color", "E1", _ERROR),
)


@pytest.mark.parametrize(("source", "target", "kind"), _CASTS)
def test_concrete_cast_kinds(matrix: _Matrix, source: str, target: str, kind: CastKind) -> None:
    types = matrix.types
    assert cast_classification(types[source], types[target], matrix.table) == kind


@pytest.mark.parametrize(
    ("source", "target", "kind"),
    (
        ("T", "T", _NOOP),
        ("T", "text", _RENDER),
        ("T", "json", _ERROR),
        ("T", "int", _ERROR),
        ("int", "T", _ERROR),
        ("array[T]", "array[T]", _NOOP),
        ("array[T]", "json", _ERROR),
        ("Box[T]", "json", _ERROR),
        ("Ph[T]", "json", _ERROR),
        ("Sh::Leaf", "Sh[T]", _UP),
        ("Sh::Node[T]", "Sh[T]", _UP),
        ("Sh[T]", "Sh::Node[T]", _DOWN),
        ("Color", "Sh[T]", _ERROR),
    ),
)
def test_open_cast_kinds(matrix: _Matrix, source: str, target: str, kind: CastKind) -> None:
    types = {**matrix.types, **matrix.open_types}
    assert cast_classification(types[source], types[target], matrix.table) == kind


@pytest.mark.parametrize("target", ("int", "json", "unit", "int -> int", "Tr[int]", "E1"))
def test_a_bottom_source_never_converts(matrix: _Matrix, target: str) -> None:
    assert cast_classification(BottomType(), matrix.types[target], matrix.table) == _NOOP


@pytest.mark.parametrize(
    ("source", "target", "action", "nominals"),
    (
        ("unit", "unit", CastAction.KEEP, ()),
        ("int", "decimal", CastAction.WIDEN, ()),
        ("decimal", "int", CastAction.NARROW, ()),
        ("unit", "text", CastAction.SHOW, ()),
        ("unit", "json", CastAction.NONE, ()),
        ("text", "json", CastAction.ENCODE, ()),
        ("text", "int", CastAction.PARSE, ()),
        ("text", "E1", CastAction.PARSE, ()),
        ("json", "int", CastAction.DECODE, ()),
        ("json", "E1", CastAction.NONE, ()),
        ("json", "unit", CastAction.NONE, ()),
        ("text", "int -> int", CastAction.NONE, ()),
        ("Color", "Wide", CastAction.KEEP, ()),
        ("Color", "Part", CastAction.CHECK, ("Color::Red",)),
        ("Wide", "Color", CastAction.CHECK, ("Color::Red", "Color::Green")),
        ("E2", "Exception", CastAction.KEEP, ()),
        ("Exception", "E2", CastAction.CHECK, ("E2",)),
        ("E2", "E3", CastAction.NONE, ()),
    ),
)
def test_cast_plans(
    matrix: _Matrix, source: str, target: str, action: CastAction, nominals: tuple[str, ...]
) -> None:
    plan = cast_plan(matrix.term(source), matrix.term(target), matrix.builder().world)

    assert plan == CastPlan(action, tuple(matrix.nominal(name) for name in nominals))


@pytest.mark.parametrize(
    ("name", "decodable"),
    (
        ("int", True),
        ("json", True),
        ("array[int]", True),
        ("dict[P, int]", True),
        ("dict[VP, int]", False),
        ("Color", True),
        ("Box[int]", True),
        ("Box[int -> int]", False),
        ("Ph[int -> int]", True),
        ("KBox[int]", True),
        ("KBox2[VP]", False),
        ("Tree[int]", True),
        ("Grow[int]", False),
        ("HasGrow", False),
        ("Handle", False),
        ("E1", False),
        ("unit", False),
        ("int -> int", False),
        ("Tr[int]", False),
    ),
)
def test_is_decodable(matrix: _Matrix, name: str, decodable: bool) -> None:
    assert is_decodable(matrix.term(name), matrix.builder().world) == decodable


def test_a_parameter_is_not_decodable(matrix: _Matrix) -> None:
    assert not is_decodable(ParamTerm(0), matrix.builder().world)


@pytest.mark.parametrize(
    ("name", "facts"),
    (
        ("P", NominalFacts(json_ok=True, hashable=True, decodable=True, key_params=())),
        ("VP", NominalFacts(json_ok=True, hashable=False, decodable=True, key_params=())),
        ("HasFn", NominalFacts(json_ok=False, hashable=False, decodable=False, key_params=())),
        ("Handle", NominalFacts(json_ok=False, hashable=False, decodable=False, key_params=())),
        ("KBox[int]", NominalFacts(json_ok=True, hashable=False, decodable=True, key_params=(0,))),
        ("KBox2[P]", NominalFacts(json_ok=True, hashable=False, decodable=True, key_params=(0,))),
        ("Color", NominalFacts(json_ok=True, hashable=True, decodable=True, key_params=())),
        ("Grow[int]", NominalFacts(json_ok=True, hashable=False, decodable=False, key_params=())),
        ("HasGrow", NominalFacts(json_ok=True, hashable=False, decodable=False, key_params=())),
        ("E1", NominalFacts(json_ok=True, hashable=True, decodable=False, key_params=())),
        ("E3", NominalFacts(json_ok=False, hashable=False, decodable=False, key_params=())),
    ),
)
def test_nominal_facts(matrix: _Matrix, name: str, facts: NominalFacts) -> None:
    assert matrix.builder().world.facts[matrix.nominal(name)] == facts


def test_exception_shapes_lead_to_their_ancestors(matrix: _Matrix) -> None:
    builder = matrix.builder()
    shapes = builder.closure([matrix.term("E2")])

    assert {matrix.nominal(name) for name in ("E2", "E1", "Exception")} <= set(shapes)
    leaf, root = shapes[matrix.nominal("E2")], shapes[matrix.nominal("Exception")]
    assert isinstance(leaf, ExceptionShape) and leaf.base == matrix.nominal("E1")
    assert isinstance(root, ExceptionShape) and root.base is None
    assert matrix.nominal("E1") in set(shape_nominals(leaf))


def test_the_world_is_built_on_lookup(matrix: _Matrix) -> None:
    world = matrix.builder().world
    assert not list(world.shapes) and not list(world.facts)

    world.shapes[matrix.nominal("P")]

    assert list(world.shapes) == [matrix.nominal("P")]
    assert len(world.shapes) == 1
    assert not world.facts
    assert world.shapes.get(NominalId(10**9)) is None
    assert world.facts.get(NominalId(10**9)) is None


def test_a_table_rebuilds_its_shapes_after_a_declaration() -> None:
    table = TypeTable()
    table.register(TypeDef(kind="record", name="A", module_id=ENTRY_ID, decl_node_id=700001))
    builder = table.shape_builder()
    assert table.shape_builder() is builder

    table.register(
        TypeDef(
            kind="record",
            name="B",
            module_id=ENTRY_ID,
            fields=(("u", UnitType()),),
            decl_node_id=700002,
        )
    )

    assert table.shape_builder() is not builder


def test_a_table_that_classified_casts_is_cacheable(matrix: _Matrix) -> None:
    matrix.table.shape_builder().world.shapes[matrix.nominal("P")]
    key = b"cast-plan-table"

    artifact_serialization.save(key, "cast-table-test", matrix.table)
    restored = artifact_serialization.load(key, "cast-table-test")

    assert isinstance(restored, TypeTable)
    types = matrix.types
    assert cast_classification(types["Color"], types["Wide"], restored) == _NOOP
