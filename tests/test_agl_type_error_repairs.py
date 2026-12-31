"""Type errors tell how to repair the program, and the repair works."""

from __future__ import annotations

import re

import pytest

from agnette.agl.typecheck.env import AglTypeError
from tests.agl.module_graph import resolve_and_check_inline_entry

_OPTION = "let some: Option[int] = Some(1)\n"
_SHAPE = "enum Shape = Circle(r: int) | Square(side: int)\n"
_BOX = "record Box\n  width: int\ndef Box::area(self) -> int = self.width\nlet box = Box(1)\n"


@pytest.mark.parametrize(
    ("setup", "wrong", "advice", "repaired"),
    [
        ("", "let x: Option[int] = 1", "Option::Some(…)", "let x: Option[int] = Option::Some(1)"),
        (_OPTION, "let x: int = some", "unwrap-or", "let x: int = some.unwrap-or(0)"),
        ("let n = 1\n", "let x: text = n", "as text", "let x: text = n as text"),
        ("let d = 2.0\n", "let x: int = d", "as int", "let x: int = d as int"),
        (
            "record R\n  a: int\nlet j: json = null\n",
            "let x: R = j",
            "as R",
            "let x: R = j as R",
        ),
        ("def one() -> int = 1\n", "let x: int = one", "Call it", "let x: int = one()"),
        (
            "",
            "def f() -> int =\n  let x = 1",
            "last item",
            "def f() -> int =\n  let x = 1\n  x",
        ),
        ("", "def f() -> unit =\n  1\n  ()", "|> ignore", "def f() -> unit =\n  1 |> ignore\n  ()"),
        ("", "Some(1) == None", "as Option[int]", "(Some(1) as Option[int]) == None"),
        ("", '"a" + 1', "interpolation", '"%{"a"}%{1}"'),
        ("", "raise 1", "Abort(message = …)", 'raise Abort(message = "1")'),
        (_BOX, "box.widht", "'width'", "box.width"),
        (_BOX, "box.are()", "'area'", "box.area()"),
        (_BOX, "box with widht = 2", "'width'", "box with width = 2"),
        (
            _SHAPE + "let s: Shape = Circle(1)\n",
            "s.side",
            "'Shape::Square'",
            "(s as Shape::Square).side",
        ),
        (
            "enum Pair[T] = Two(x: T, y: T) | Zero\n",
            "let f: int -> Pair[text] = Pair::Two(1, ?)",
            "'int' and 'text'",
            "let f: int -> Pair[int] = Pair::Two(1, ?)",
        ),
        ("", "let f = print(?)", "annotate", "let f: int -> unit = print(?)"),
    ],
)
def test_error_names_a_repair_that_type_checks(
    setup: str, wrong: str, advice: str, repaired: str
) -> None:
    with pytest.raises(AglTypeError) as raised:
        resolve_and_check_inline_entry(setup + wrong)
    assert advice in str(raised.value)
    resolve_and_check_inline_entry(setup + repaired)


@pytest.mark.parametrize(
    ("wrong", "types"),
    [
        ('let x: Agent = "a"', {"Agent", "text"}),
        ('let x: int = "1"', {"int", "text"}),
        ('var x = 1\nx := "1"', {"int", "text"}),
        ('(Some(1) as Option[int]) == Some("a")', {"Option[int]", "Option::Some[text]"}),
        ('let x: int = fn () => "a"', {"int", "() -> text"}),
        ("let j: json = 1\nlet x: text = j", {"text", "json"}),
        ("def f(b: bool) -> int = if b => print(1) | else => 2", {"int", "unit"}),
    ],
)
def test_mismatch_without_a_certain_repair_quotes_only_the_two_types(
    wrong: str, types: set[str]
) -> None:
    with pytest.raises(AglTypeError) as raised:
        resolve_and_check_inline_entry(wrong)
    assert set(re.findall(r"'([^']+)'", str(raised.value))) == types


@pytest.mark.parametrize(
    ("setup", "call", "named"),
    [
        ("let g = fn (x: int) => x\n", "g::[text](1)", "'g'"),
        ("def f(g: int -> int) -> int = ", "g::[text](1)", "'g'"),
        ("def make() -> int -> int = fn (x: int) => x\n", "make()::[text](1)", "name"),
        ("let g = fn (x: int) => x\n", "g::[text]", "'g'"),
    ],
)
def test_function_value_rejects_type_arguments(setup: str, call: str, named: str) -> None:
    with pytest.raises(AglTypeError) as raised:
        resolve_and_check_inline_entry(setup + call)
    assert "type argument" in str(raised.value)
    assert named in str(raised.value)


@pytest.mark.parametrize(
    ("call", "facts"),
    [
        ("g(1, 2)", ("'g'", "1 argument", "got 2")),
        ("x(1)", ("'x'", "not a function", "'int'")),
        ("x(a = 1)", ("'x'", "not a function", "'int'")),
        ("(fn (y: int) => y)(1, 2)", ("1 argument", "got 2")),
    ],
)
def test_value_call_error_names_the_callee(call: str, facts: tuple[str, ...]) -> None:
    with pytest.raises(AglTypeError) as raised:
        resolve_and_check_inline_entry(f"let x = 1\nlet g = fn (y: int) => y\n{call}")
    assert all(fact in str(raised.value) for fact in facts)
