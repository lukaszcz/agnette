"""What rejections of a program tell to write instead."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.diagnostics import AglError
from tests._agl_helpers import check_agl_program


def rejection(tmp_path: Path, source: str, **modules: str) -> str:
    """The message rejecting the program *source*, which may import *modules*."""
    with pytest.raises(AglError) as raised:
        check_agl_program(tmp_path, {"entry": source, **modules})
    return str(raised.value)


_IN_MAIN = "program def main() -> unit =\n  let x = 1\n  "


@pytest.mark.parametrize(
    ("statement", "form"),
    [
        ("if x == 1:\n    print x", "'if cond => a else => b'"),
        ("if x == 1 { print x }", "'if cond => a else => b'"),
        ("if x == 1 then print x else print 2", "'if cond => a else => b'"),
        ("let y = 1 if x == 1 else 2", "'if cond => a else => b'"),
        ("let y = f(1) ? 1 : 2", "'if cond => a else => b'"),
        ("if x == 1 =>\n    print 1\n  elif x == 2 =>\n    print 2", "'| cond => ...'"),
        ("match x with\n  | 1 => print 1", "'case x of | pattern => a"),
        ("match x with\n  print 1", "'case x of | pattern => a"),
        ("case x:\n    | 1 => print 1", "'case x of | pattern => a"),
        ("for y in [1]:\n    print y", "'for x in xs do ... done'"),
        ("while true {\n    print x\n  }", "'while cond do ... done'"),
        ("try\n    print 1\n  catch E: Exception =>\n    print 2", "catch E as e => ..."),
        ("let mut y = 2", "'var x = ...'"),
        ("if x = 1 => print x", "'=='"),
        ("x = 2", "':='"),
        ("if x<=1 => print x", "'x <= ...' with spaces"),
        ("if x!=1 => print x", "'x != ...' with spaces"),
        ("x+=1", "'x := x + ...'"),
        ("x%=1", "':='"),
        ("if x is 2 => print x", "'=='"),
        ("if x is not 2 => print x", "'!='"),
        ("let f = |y| y", "'fn(x: int) => ...'"),
        ("let f = lambda y: y", "'fn(x: int) => ...'"),
        ("let f = (y: int) => y", "'fn(x: int) => ...'"),
        ("print(main(x: 1))", "'f(x = 1)'"),
        ("print(main(1, x: 1))", "'f(x = 1)'"),
        ("print main 1 2", "'f(x, y)'"),
        ("// a remark here", "'#'"),
        ("-- a remark here", "'#'"),
        ('print f"a %{x} b"', "no prefix"),
        ('print f"{x}"', "no prefix"),
        ('print "\\d"', "'\\\\d'"),
    ],
)
def test_a_borrowed_statement_names_the_form_agl_writes(
    tmp_path: Path, statement: str, form: str
) -> None:
    assert form in rejection(tmp_path, f"{_IN_MAIN}{statement}\n")


@pytest.mark.parametrize(
    ("declaration", "form"),
    [
        ("func f(x: int) -> int = x", "'def f(x: int) -> int = ...'"),
        ("fn f(x: int) -> int = x", "'def f(x: int) -> int = ...'"),
        ("def f(x: int): int = x", "'def f(x: int) -> int = ...'"),
        ("def f(x: int | null) -> int = 1", "Option[int]"),
        ("def f[T](x: T) -> T where Eq[T] = x", "'def f[T]{Eq[T]}"),
        ("def f<T>(x: T) -> int = 1", "'f[T]'"),
        ("def f(x: array<int>) -> int = 1", "'array[...]'"),
        ("def f(x: int?) -> int = 1", "'Option[int]'"),
        ("struct P(x: int)", "'record P(x: int, y: int)'"),
        ("record P { x: int }", "'record P(x: int, y: int)'"),
        ("enum C { Red, Green }", "'enum C = Red | Green'"),
        ("const x = 1", "'let x = ...'"),
        ("static def f() -> int = 1", "'static'"),
        ("import std.text", "'import a/b'"),
        ("import std/text::(trim)", "'import a/b::{name}'"),
        ("export std/text::(trim)", "'export a/b::{name}'"),
        ("use std/text::(trim)", "'use S::{name}'"),
        ("import std/text\nuse std/text", "'use S as T'"),
        ("enum C = A | B\n\nscope S\n  use C hiding A\nend S", "'use S::*'"),
        ("/* a remark */\nlet x = 1", "'#'"),
        ("let x =\u00a01", "ordinary space"),
    ],
)
def test_a_borrowed_declaration_names_the_form_agl_writes(
    tmp_path: Path, declaration: str, form: str
) -> None:
    assert form in rejection(tmp_path, f"{declaration}\n")


def test_a_syntax_error_no_known_habit_explains_gets_no_hint(tmp_path: Path) -> None:
    message = rejection(tmp_path, "import std/text\n\ndef f(x: int | text) -> int = 1\n")
    assert message.count(". ") == 0
    assert "import" not in rejection(tmp_path, "import std/text\n) + 1\n")
    assert "if cond" not in rejection(tmp_path, "let x = f(?, ? 1)\n")


_LIBRARY = """\
let retry-limit = 3

let mutable-looking = 4

record Reply
  text: text

enum Shade = Dark | Light

scope Tools
  def helper() -> int = 1
end Tools
"""


@pytest.mark.parametrize(
    ("source", "advice"),
    [
        ("import lib::*\nlet y = retry_limit", "'retry-limit'"),
        ("import lib\nlet y = retry-limit", "'lib::retry-limit'"),
        ('import lib\nimport std/text\nlet y = trim("a")', "'text::trim'"),
        ("import other\nlet y = retry-limit", "'import lib::{retry-limit}'"),
        ("import lib::*\nlet y = retry-limit-1", "'retry-limit - 1' with spaces"),
        ("import lib\nlet y: Replay = 1", "'lib::Reply'"),
        ("import lib::*\nlet y: Replay = 1", "'Reply'"),
        ("import other\nlet y: Reply = 1", "'import lib::{Reply}'"),
        ('let y: string = "a"', "'text'"),
        ("let y: Json = null", "'json'"),
        ("let y = true && false", "'and'"),
        ('let y = r"a"', "no prefix"),
        ("import lib\nlet y = lib::Shade", "'lib::Shade::Dark'"),
        ('let y = int("1")', "'x as int'"),
        ("let y = str(1)", "'x as text'"),
        ("let y = unit", "'()'"),
        ("def f[T](x: T) -> int = T", "type name"),
        ("def f(a: int, b: int) -> int = a\nlet y = f(_, 1)", "'?'"),
        ("import std/{fs, json}", "'import a/b'"),
        ("import std/fs, std/json", "'import a/b'"),
        ("import lib\nlet y = lib::Shade::Drak", "'Dark'"),
        ("import lib\nlet y = lib::Shade::Blue", "'Dark', 'Light'"),
        ("import lib\nlet y = lib::helper()", "'lib::Tools::helper'"),
        ("import lib\nlet y = lib::Tols::helper", "'Tools'"),
        ("import lib\nlet y = lib::Shad::Dark", "'Shade'"),
        ("import lib as library\nlet y = librari::retry-limit", "'library'"),
        ("import other\nlet y = lib::retry-limit", "'import lib'"),
        ("let retry-limit = 1\nlet y = ::retry-limt", "'retry-limit'"),
        ("scope shade\n  let b = 1\nend shade\n\nlet y = ::shad::b", "'shade'"),
        ("import lib::{retry-limits}", "'retry-limit'"),
        ("import lib::{helper}", "'Tools::helper'"),
        ("import libs", "'lib'"),
        ("import text", "'std/text'"),
        ("import std/tex", "'std/text'"),
        ("def f[T](x: T) -> T::Item = x", "type parameter"),
        ("import lib\ndef f(x: lib::/lib::Reply) -> int = 1", "begin"),
        ("import lib::* hiding Reply\nlet y: Reply = 1", "'hiding'"),
        ("import lib::*\ndef f() -> unit =\n  var steps = 1\n  step := 2", "'steps'"),
        ("def f() -> unit =\n  step := 2", "'var step = ...'"),
        (
            "import lib::*\ndef f(s: Shade) -> int = case s of | Drak => 1 | _ => 2",
            "'Dark'",
        ),
        (
            "def f(a: int, @arg-named other: int) -> int = a\ndef g(othr: int) -> int = f(1, othr)",
            "'other'",
        ),
        ("type A = array[A]", "'record'"),
        ("infixl <+>\ninfixl <+>\ndef <+>(a: int, b: int) -> int = a", "already declared"),
    ],
)
def test_a_name_that_selects_nothing_is_answered_with_what_works(
    tmp_path: Path, source: str, advice: str
) -> None:
    other = "import lib\n\nlet unrelated = 1\n"
    assert advice in rejection(tmp_path, f"{source}\n", lib=_LIBRARY, other=other)


@pytest.mark.parametrize(
    "source",
    ["let y: helper = 1", "let y = helper::f()", "let y: limit = 1", "let y = limit::f()"],
)
def test_importing_a_value_is_not_advised_where_a_type_or_qualifier_is_read(
    tmp_path: Path, source: str
) -> None:
    modules = {"lib": "let limit = 3\n\ndef helper() -> int = 1\n", "other": "import lib\n"}
    assert "import lib" not in rejection(tmp_path, f"import other\n{source}\n", **modules)


def test_an_unknown_operator_named_type_is_not_told_to_take_type_arguments(
    tmp_path: Path,
) -> None:
    assert "[" not in rejection(tmp_path, "let y: <+> = 1\n")


def test_an_ambiguous_name_is_reported_with_every_declaration_it_reaches(tmp_path: Path) -> None:
    modules = dict.fromkeys(("a", "b", "c"), "def f() -> int = 1\n")
    message = rejection(tmp_path, "import a::*\nimport b::*\nimport c::*\nlet y = f()\n", **modules)
    assert all(f"'{name}::f'" in message for name in modules)


@pytest.mark.parametrize(
    ("source", "advice"),
    [
        ('@docs("x")\nlet x = 1', "'@doc'"),
        ("@bogus\nrecord R\n  x: int", "'@opaque'"),
        ("@arg-named\nlet x = 1", "function declaration"),
        ("@doc\nlet x = 1", "'@doc(\"...\")'"),
        ("@test([1, 2])\ndef f(x: int) -> unit = ()", "'@cases([...])'"),
        ("@allow\nlet x = 1", "'@allow(\"...\")'"),
        ("@config\nprogram def f() -> unit = ()", "'@config(name = value)'"),
        ('@exempts("nope")\ndef f() -> int = 1', "'unquoted-exec-hole'"),
        ('def f(@param a: int = 1, @param @opt-name("a") b: int = 2) -> int = 1', "'@opt-name'"),
    ],
)
def test_a_misused_attribute_is_answered_with_what_works(
    tmp_path: Path, source: str, advice: str
) -> None:
    assert advice in rejection(tmp_path, f"{source}\n")


@pytest.mark.parametrize("callee", ["Slot", "fill"])
def test_a_generic_result_that_does_not_fit_names_what_it_is_given_to(
    tmp_path: Path, callee: str
) -> None:
    source = (
        "record Slot[T]\n  items: array[int]\n  tag: T\n"
        "def fill[T](items: array[int], tag: T) -> T = tag\n"
        "def none[A]() -> dict[A, A] = {}\n"
        f"def f() -> unit =\n  let x = {callee}(none(), 1)\n  ()\n"
    )
    assert f"'{callee}'" in rejection(tmp_path, source)


@pytest.mark.parametrize("chain", ["lib::f::x", "/lib::f::x", "S::f::x", "::S::f::x"])
def test_a_chain_through_a_function_is_not_told_to_reach_the_qualifier_it_starts_with(
    tmp_path: Path, chain: str
) -> None:
    source = f"import lib\n\nscope S\n  def f() -> int = 1\nend S\n\nlet y = {chain}\n"
    message = rejection(tmp_path, source, lib="def f() -> int = 1\n")
    assert "import" not in message.replace("imported", "")
    assert "'lib'" not in message
    assert "'S'" not in message


def test_a_method_of_a_missing_imported_type_names_the_type(tmp_path: Path) -> None:
    source = "import lib\ndef lib::Nope::m(self) -> int = 1\nprogram def main() -> unit = ()"
    assert "lib::Nope" in rejection(tmp_path, source, lib="record Base\n  x: int")
