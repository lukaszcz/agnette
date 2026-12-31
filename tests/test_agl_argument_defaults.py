"""Function defaults read earlier parameters at each call."""

from decimal import Decimal
from pathlib import Path

import pytest

from agnette.agl.semantics.values import DecimalValue, IntValue, JsonValue, TextValue
from agnette.agl.typecheck.env import AglTypeError
from tests._agl_helpers import doubling_texts
from tests.agl.ir_harness import (
    evaluate_ir,
    evaluate_ir_output,
    evaluate_ir_with_externs,
    lower_inline_ir,
)


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        ("f()", 8),
        ("f(12)", 13),
        ("f(x = 20)", 21),
        ("f(y = 30, x = 20)", 31),
        ("f(z = 40)", 40),
    ],
)
def test_defaults_follow_bound_values(call: str, expected: int) -> None:
    source = (
        "let x = 100\n"
        "def f(x: int = 7, y: int = x, z: int = y + 1) -> int = z\n"
        f"let result = {call}\n()\n"
    )
    assert evaluate_ir(source)["result"] == IntValue(expected)


def test_default_uses_callee_parameter_not_caller_parameter() -> None:
    source = (
        "def f(x: int = 7, y: int = x) -> int = y\n"
        "def caller(x: int) -> int = f()\n"
        "let result = caller(99)\n()\n"
    )
    assert evaluate_ir(source)["result"] == IntValue(7)


@pytest.mark.parametrize("call", ["f(9)", "partial(9)"])
def test_generic_defaults_through_direct_and_partial_calls(call: str) -> None:
    source = (
        "def f[T](x: T, y: T = x) -> T = y\n"
        "let partial: int -> int = f::[int](?)\n"
        f"let result = {call}\n()\n"
    )
    assert evaluate_ir(source)["result"] == IntValue(9)


def test_generic_default_can_call_its_function_at_a_different_type() -> None:
    source = 'def f[T](x: T, n: int = f::[text]("x", 0)) = n\nlet result = f(1)\n()\n'
    assert evaluate_ir(source)["result"] == IntValue(0)


@pytest.mark.parametrize("call", ["box.read()", "Box::read(box)"])
def test_method_default_reads_self(call: str) -> None:
    source = (
        "record Box\n  value: int\n"
        "def Box::read(self, value: int = self.value) -> int = value\n"
        "let box = Box(value = 23)\n"
        f"let result = {call}\n()\n"
    )
    assert evaluate_ir(source)["result"] == IntValue(23)


@pytest.mark.parametrize("call", ["f()", "f(13)", "partial(13)"])
def test_extern_defaults_read_parameters(tmp_path: Path, call: str) -> None:
    source = (
        "extern def f(x: int = 7, y: int = x, z: int = y + 1) -> int\n"
        "let partial: int -> int = f(?)\n"
        f"let result = {call}\n()\n"
    )
    result, _ = evaluate_ir_with_externs(source, "def f(x, y, z): return z\n", tmp_path)
    assert result["result"] == IntValue(8 if call == "f()" else 14)


# ``Secs`` reads its own notation.
_SECS = """\
record Secs
  total: int

instance Parse[Secs]
  def parse(source: text, origin) = Secs(total = parse::[int](source.replace("s", "")))

"""


def test_extern_default_reads_decodable_evidence(tmp_path: Path) -> None:
    source = 'extern def f[T]{Decodable[T]}(x: T = parse("42")) -> T\nlet result = f::[int]()\n()\n'
    companion = "def f(contract, x):\n    assert contract.label == 'int'\n    return x\n"
    result, _ = evaluate_ir_with_externs(source, companion, tmp_path)
    assert result["result"] == IntValue(42)


@pytest.mark.parametrize(
    ("declarations", "call", "value"),
    [
        ("extern def f[T](x: T, s: text = show([x])) -> text", "f(1)", "[1]"),
        ("extern def f[T]{Show[T]}(x: T, s: text = show([x])) -> text", "f(1)", "[1]"),
        (
            'extern def f[T]{Decodable[T]}(x: T = parse("3s")) -> text',
            "f::[Secs]()",
            "Secs(total = 3)",
        ),
        (
            'extern def f[T]{Decodable[T]}(x: array[T] = parse("[\\"3s\\"]")) -> text\n'
            "def g[U]{Decodable[U]}() -> text = f::[U]()",
            "g::[Secs]()",
            "[Secs(total = 3)]",
        ),
        (
            "extern def f[T]{Decodable[T]}(s: text, x: T = parse(s)) -> text\n"
            "let value: (text) -> text = fn(s: text) => f::[Secs](s)",
            'value("4s")',
            "Secs(total = 4)",
        ),
    ],
    ids=["inferred show", "written show", "own parse", "forwarded", "in a lambda"],
)
def test_an_extern_default_takes_what_it_needs_from_the_call(
    declarations: str, call: str, value: str, tmp_path: Path
) -> None:
    source = f"{_SECS}{declarations}\nlet result = {call}\n()\n"
    # The companion receives the written entries and the parameters only.
    companion = (
        "def f(*args):\n"
        "    value = args[-1]\n"
        "    return value if isinstance(value, str) else repr_value(value)\n"
        "def repr_value(value):\n"
        "    if not hasattr(value, 'total'):\n"
        "        return '[' + ', '.join(map(repr_value, value)) + ']'\n"
        "    return f'Secs(total = {value.total})'\n"
    )
    result, _ = evaluate_ir_with_externs(source, companion, tmp_path)
    assert result["result"] == TextValue(value)


def test_default_closure_captures_the_earlier_argument() -> None:
    source = (
        "def f(x: int, get: () -> int = (fn() => x)) -> () -> int = get\n"
        "let first = f(7)\n"
        "let second = f(12)\n"
        "let a = first()\n"
        "let b = second()\n()\n"
    )
    result = evaluate_ir(source)
    assert result["a"] == IntValue(7)
    assert result["b"] == IntValue(12)


def test_default_does_not_reevaluate_the_earlier_argument() -> None:
    source = (
        "var calls = 0\n"
        "def next() -> int =\n  calls := calls + 1\n  calls\n"
        "def f(x: int = next(), y: int = x) = y\n"
        "let a = f()\n"
        "let b = f()\n()\n"
    )
    result = evaluate_ir(source)
    assert result["a"] == IntValue(1)
    assert result["b"] == IntValue(2)
    assert result["calls"] == IntValue(2)


def test_field_default_naming_a_module_constant_is_fresh_for_every_record() -> None:
    source = (
        "let base = [1, 2]\n"
        "record Bag\n  items: array[int] = base\n"
        "let first = Bag()\n"
        "first.items.push(3)\n"
        'print "%{first.items} %{Bag().items} %{base}"\n'
    )
    assert evaluate_ir_output(source) == "[1, 2, 3] [1, 2] [1, 2]\n"


@pytest.mark.parametrize(
    ("declaration", "construction"),
    [
        ("record Note", "Note()"),
        ("exception Note extends Exception", 'Note(message = "")'),
        ("enum Page\n  | Note", "Page::Note()"),
    ],
    ids=["record", "exception", "enum-member"],
)
def test_field_default_reads_constants_that_each_name_the_previous_one_twice(
    declaration: str, construction: str
) -> None:
    indent = "      " if declaration.startswith("enum") else "  "
    source = (
        f"{doubling_texts()}"
        f'{declaration}\n{indent}body: text = "[%{{t64}}]"\n'
        f"print {construction}.body\n"
    )
    assert evaluate_ir_output(source) == "[]\n"


def test_field_default_shares_the_nodes_of_constants_that_each_name_the_previous_one_twice() -> (
    None
):
    trees = "".join(f"let c{n}: Tree = Node(c{n - 1}, c{n - 1})\n" for n in range(1, 65))
    source = (
        "enum Tree\n  | Leaf\n  | Node(left: Tree, right: Tree)\n"
        f"let c0: Tree = Leaf\n{trees}"
        "record Forest\n  tree: Tree = c64\n"
        "print(Forest().tree is Node)\n"
    )
    assert evaluate_ir_output(source) == "true\n"


@pytest.mark.parametrize(
    "default",
    ["[row, row]", "rows", "[row, alias]"],
)
def test_field_default_reads_one_value_of_a_constant_it_names_twice(default: str) -> None:
    source = (
        "let row = [1]\nlet alias = row\nlet rows = [alias, row]\n"
        f"record Grid\n  rows: array[array[int]] = {default}\n"
        "let first = Grid()\n"
        "first.rows[0].push(2)\n"
        'print "%{first.rows} %{Grid().rows} %{rows}"\n'
    )
    assert evaluate_ir_output(source) == "[[1, 2], [1, 2]] [[1], [1]] [[1], [1]]\n"


def test_field_defaults_of_one_record_share_no_constant() -> None:
    source = (
        "let row = [1]\n"
        "record Pair\n  left: array[int] = row\n  right: array[int] = row\n"
        "let pair = Pair()\n"
        "pair.left.push(2)\n"
        'print "%{pair.left} %{pair.right}"\n'
    )
    assert evaluate_ir_output(source) == "[1, 2] [1]\n"


def test_field_default_converts_a_constant_to_the_type_of_each_place_naming_it() -> None:
    source = (
        "let one = 1\nlet half: decimal = one\n"
        "record Mix\n"
        "  a: int\n"
        "  b: decimal\n"
        "  c: json\n"
        "  d: json\n"
        "record Box\n  mix: Mix = Mix(one, one, one, half)\n"
        "let mix = Box().mix\n"
        "let a = mix.a\nlet b = mix.b\nlet c = mix.c\nlet d = mix.d\n()\n"
    )
    found = evaluate_ir(source)
    assert [found[name] for name in "abcd"] == [
        IntValue(1),
        DecimalValue(Decimal(1)),
        JsonValue(1),
        JsonValue(Decimal(1)),
    ]


def test_parameter_default_is_typechecked_against_its_parameter() -> None:
    with pytest.raises(AglTypeError):
        lower_inline_ir("def f(x: int, y: text = x) -> text = y\n()\n")
