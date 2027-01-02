"""Trait methods in the REPL: derived methods declared and superseded across entries."""

from __future__ import annotations

from pathlib import Path

from agnette.agl.semantics.values import IntValue, TextValue
from agnette.agl.typecheck.env import AglTypeError
from tests._agl_helpers import eval_ok, repl_session, repl_session_with_root
from tests._repl_histories import Fails, History, Rejected, assert_histories

_DISPLAY = "trait Display[A]\n  def display(self) -> text"
_DISPLAY_INT = 'instance Display[int]\n  def display(self) = "i%{self}"'
_SHOUT = 'def Display::shout(self) -> text = "%{self.display()}!"'
_LOUD = "def loud[A]{Display[A]}(x: A) -> text = x.shout()"


def test_derived_methods_and_instances_declared_and_superseded_across_entries(
    tmp_path: Path,
) -> None:
    shown = (_DISPLAY, _DISPLAY_INT)
    assert_histories(
        tmp_path,
        {
            "a method, its caller and a member's caller": History(
                (
                    *shown,
                    _SHOUT,
                    _LOUD,
                    "def described[A]{Display[A]}(x: A) -> text = x.display()",
                ),
                {"loud(4)": TextValue("i4!"), "described(5)": TextValue("i5")},
            ),
            "a redeclared method": History(
                (*shown, _SHOUT, _LOUD, 'def Display::shout(self) -> text = "new"', _LOUD),
                {"loud(4)": TextValue("new")},
            ),
            "a rejected method": History(
                (*shown, Rejected("def Display::shout(self) -> text = 1"), _SHOUT, _LOUD),
                {"loud(4)": TextValue("i4!")},
            ),
            "a redeclared trait, without the old one's methods": History(
                (*shown, _SHOUT, _DISPLAY, Rejected(_LOUD)), {}
            ),
            "a subtrait repeating a member of the trait beside it": History(
                (
                    *shown,
                    Rejected(
                        "trait Display[A]\n  def display(self) -> int\n\n"
                        "trait Framed[A] extends Display[A]\n  def display(self) -> int"
                    ),
                ),
                {"4.display()": TextValue("i4")},
            ),
            "an alias of a redeclared trait": History(
                (
                    *shown,
                    "type Alias[A] = Display[A]",
                    "trait Display[A]",
                    "def described[A]{given: Alias[A]}(x: A) -> text = given.display(x)",
                ),
                {"described(4)": TextValue("i4")},
            ),
            "an instance after the method": History(
                (_DISPLAY, _SHOUT, Rejected("4.shout()"), _DISPLAY_INT),
                {"4.shout()": TextValue("i4!"), "4.display()": TextValue("i4")},
            ),
            "a redeclared instance": History(
                (
                    *shown,
                    _SHOUT,
                    "let n = 4",
                    'instance Display[int]\n  def display(self) = "new"',
                ),
                {"n.shout()": TextValue("new!")},
            ),
        },
    )


def test_a_superseded_or_failed_trait_has_no_methods_on_concrete_receivers(tmp_path: Path) -> None:
    shown = (_DISPLAY, _DISPLAY_INT, _SHOUT)
    record = "record Display\n  value: int"
    assert_histories(
        tmp_path,
        {
            "a trait declared again": History(
                (*shown, _DISPLAY, _DISPLAY_INT),
                {"4.shout()": AglTypeError, "4.display()": TextValue("i4")},
            ),
            "a trait with another member": History(
                (
                    *shown,
                    "def g[A]{Display[A]}(x: A) -> text = display(x)",
                    "let before = 4.shout()",
                    "trait Display[A]\n  def other(self) -> text",
                ),
                {
                    "before": TextValue("i4!"),
                    "4.shout()": AglTypeError,
                    "4.display()": AglTypeError,
                    "g(1)": TextValue("i1"),
                },
            ),
            "a record, then the trait": History(
                (
                    *shown,
                    "def retained(x: int) -> text = x.shout()",
                    Fails(f"let boom = [1][9]\n{record}"),
                    "let before = 4.shout()",
                    record,
                    Rejected("4.shout()"),
                    Rejected("4.display()"),
                    "let kept = retained(4)",
                    _DISPLAY,
                    _DISPLAY_INT,
                ),
                {
                    "before": TextValue("i4!"),
                    "kept": TextValue("i4!"),
                    "4.display()": TextValue("i4"),
                    "4.shout()": AglTypeError,
                },
            ),
            "a rejected entry": History(
                (Rejected(f'{_DISPLAY}\n  def extra(self) -> text\nlet n: int = "x"'),),
                {"4.extra()": AglTypeError},
            ),
        },
    )


def test_trait_members_use_what_other_entries_declare(tmp_path: Path) -> None:
    assert_histories(
        tmp_path,
        {
            "operators": History(
                (
                    "trait Cat[A]\n  def +++(self, other: A) -> A",
                    "instance Cat[int]\n  def +++(self, other) = self * 10 + other",
                    "infixl +++ at 5",
                    "def Cat::<<>>(self, other: Self) -> Self = other +++ self",
                ),
                {
                    "1 +++ 2": IntValue(12),
                    "Cat::+++(3, 4)": IntValue(34),
                    "Cat::<<>>(3, 4)": IntValue(43),
                },
            ),
            "a member named after an exception": History(
                (
                    "trait Cast[A]\n  def Abort(self) -> int",
                    "instance Cast[int]\n  def Abort(self) = self",
                ),
                {
                    'try raise Abort(message = "boom") catch Abort as e => e.message': (
                        TextValue("boom")
                    ),
                    "Cast::Abort(3)": IntValue(3),
                    "4.Abort()": IntValue(4),
                },
            ),
            "a default body rendering a later type": History(
                (
                    "trait Named[T]\n  def name(self) -> text = show(self)\n"
                    "  def pick[U](x: U) -> text = show(x)",
                    "record Celsius\n  degrees: int",
                    'instance Show[Celsius]\n  def show(self) = "c"',
                    "instance Named[Celsius]",
                    "instance[T] Named[array[T]]\n  def name(self) = show(self[0])",
                    "let n: Named[Celsius] = Named()",
                ),
                {
                    "Celsius(1).name()": TextValue("c"),
                    "[Celsius(1)].name()": TextValue("c"),
                    '"%{n.name(Celsius(1))}%{n.pick(Celsius(1))}"': TextValue("cc"),
                },
            ),
            "a default body whose function is redeclared": History(
                (
                    'def helper[T](x: T) -> text = "first"',
                    "trait Named[T]\n  def name(self) -> text = helper(self)",
                    "record R",
                    "let kept: Named[R] = Named()",
                    "def call[T](n: Named[T], x: T) -> text = n.name(x)",
                    'def helper[T](x: T) -> text = "second"',
                    'let both = "%{call(kept, R())}%{call(Named::[R](), R())}"',
                    "trait Named[T]\n  def name(self) -> text = helper(self)",
                    "let renewed: Named[R] = Named()",
                ),
                {
                    "both": TextValue("firstfirst"),
                    '"%{call(kept, R())}%{renewed.name(R())}"': TextValue("firstsecond"),
                },
            ),
        },
        library=True,
    )


def test_a_redeclared_nested_record_is_rejected_where_the_old_one_is_meant() -> None:
    s = repl_session(default_stdlib=False)
    tag = "record Tag\n  n: int"
    eval_ok(
        s,
        f"{tag}\nrecord Pair[A, B]\n  first: A\n  second: B\n"
        "enum S[U] = ::Pair[Tag, U]\ndef S::m[U](self) -> int = 1\n"
        "type TP[U] = Pair[Tag, U]",
    )
    case = "case Pair(Tag(5), 2) of\n  | TP(first, second) => first.n + second"
    assert eval_ok(s, "Pair(Tag(1), 2).m()").value == IntValue(1)
    assert eval_ok(s, case).value == IntValue(7)
    eval_ok(s, tag)

    method, pattern = s.eval_entry("Pair(Tag(1), 2).m()"), s.eval_entry(case)

    assert not method.ok
    assert (method.diagnostics[0].line, method.diagnostics[0].column) == (1, 1)
    assert not pattern.ok
    assert pattern.diagnostics[0].line == 2


def test_trait_dispatchers_survive_an_import_initializer_failure(tmp_path: Path) -> None:
    # Distinct resource calls resolve to the same key at runtime.
    (tmp_path / "asset.txt").touch()
    (tmp_path / "alias.txt").symlink_to("asset.txt")
    (tmp_path / "broken.agl").write_text(
        "import std/package::{resource}\n"
        'let boom = {resource("asset.txt"): 1, resource("alias.txt"): 2}\n',
        encoding="utf-8",
    )
    s = repl_session_with_root(tmp_path, default_stdlib=False)

    failed = s.eval_entry(
        "import broken\n"
        "trait Adjust[A]\n"
        "  def add(x: A, n: int = 3) -> int\n"
        "  def mul(x: A, n: int = 4) -> int"
    )
    assert failed.error is not None
    assert failed.error.type_name == "DuplicateKeyError"
    declared = s.eval_entry(
        "instance adjust: Adjust[int]\n  def add(x, n) = x + n\n  def mul(x, n) = x * n"
    )
    assert declared.ok, declared.diagnostics

    assert s.eval_entry("adjust.add(5, 2)").value == IntValue(7)
    assert s.eval_entry("adjust.add(5) + adjust.mul(5)").value == IntValue(28)


def test_bindings_list_named_instances_with_their_heads() -> None:
    s = repl_session(default_stdlib=False)
    assert s.eval_entry("trait Named[T]\n  def name(self) -> text").ok
    assert s.eval_entry('instance plain: Named[int]\n  def name(self) = "p"').ok
    assert s.eval_entry('instance listed[T]: Named[array[T]]\n  def name(self) = "a"').ok

    listed = {name: str(typ) for name, typ, _value in s.bindings()}

    assert listed == {"plain": "Named[int]", "listed": "Named[array[T]]"}
