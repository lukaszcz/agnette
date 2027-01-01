"""Trait methods in the REPL: derived methods declared and superseded across entries."""

from __future__ import annotations

from pathlib import Path

from agnette.agl.repl import ReplSession
from agnette.agl.semantics.values import IntValue, TextValue
from tests._agl_helpers import repl_session, repl_session_with_root

_DISPLAY = "trait Display[A]\n  def display(self) -> text"
_DISPLAY_INT = 'instance Display[int]\n  def display(self) = "i%{self}"'
_SHOUT = 'def Display::shout(self) -> text = self.display() ++ "!"'
_LOUD = "def loud[A]{Display[A]}(x: A) -> text = x.shout()"


def _session_with_display() -> ReplSession:
    session = repl_session()
    assert session.eval_entry(_DISPLAY).ok
    assert session.eval_entry(_DISPLAY_INT).ok
    return session


def test_a_derived_method_and_its_caller_are_declared_in_later_entries() -> None:
    s = _session_with_display()

    method = s.eval_entry(_SHOUT)
    caller = s.eval_entry(_LOUD)
    called = s.eval_entry("loud(4)")
    members = s.eval_entry("def described[A]{Display[A]}(x: A) -> text = x.display()")

    assert method.ok, method.diagnostics
    assert caller.ok, caller.diagnostics
    assert called.value == TextValue("i4!")
    assert members.ok, members.diagnostics
    assert s.eval_entry("described(5)").value == TextValue("i5")


def test_a_redeclared_derived_method_supersedes_the_earlier_one() -> None:
    s = _session_with_display()
    assert s.eval_entry(_SHOUT).ok
    assert s.eval_entry(_LOUD).ok

    redeclared = s.eval_entry('def Display::shout(self) -> text = "new"')
    refreshed = s.eval_entry(_LOUD)

    assert redeclared.ok, redeclared.diagnostics
    assert refreshed.ok, refreshed.diagnostics
    assert s.eval_entry("loud(4)").value == TextValue("new")


def test_a_failing_derived_method_entry_leaves_no_declaration() -> None:
    s = _session_with_display()

    failed = s.eval_entry("def Display::shout(self) -> text = 1")
    method = s.eval_entry(_SHOUT)
    caller = s.eval_entry(_LOUD)

    assert not failed.ok
    assert method.ok, method.diagnostics
    assert caller.ok, caller.diagnostics
    assert s.eval_entry("loud(4)").value == TextValue("i4!")


def test_a_redeclared_trait_does_not_inherit_the_derived_methods_of_the_old_one() -> None:
    s = _session_with_display()
    assert s.eval_entry(_SHOUT).ok

    redeclared = s.eval_entry(_DISPLAY)
    caller = s.eval_entry(_LOUD)

    assert redeclared.ok, redeclared.diagnostics
    assert not caller.ok


def test_a_subtrait_declared_with_a_redeclared_trait_cannot_repeat_its_members() -> None:
    s = _session_with_display()

    redeclared = s.eval_entry(
        "trait Display[A]\n  def display(self) -> int\n\n"
        "trait Framed[A] extends Display[A]\n  def display(self) -> int"
    )

    assert not redeclared.ok
    assert s.eval_entry("4.display()").value == TextValue("i4")


def test_a_constraint_alias_keeps_its_trait_after_redeclaration() -> None:
    s = _session_with_display()
    assert s.eval_entry("type Alias[A] = Display[A]").ok
    assert s.eval_entry("trait Display[A]").ok

    declared = s.eval_entry("def described[A]{given: Alias[A]}(x: A) -> text = given.display(x)")

    assert declared.ok, declared.diagnostics
    assert s.eval_entry("described(4)").value == TextValue("i4")


def test_a_trait_method_reaches_a_concrete_receiver_through_a_later_instance() -> None:
    s = repl_session()
    assert s.eval_entry(_DISPLAY).ok
    assert s.eval_entry(_SHOUT).ok

    before = s.eval_entry("4.shout()")
    declared = s.eval_entry(_DISPLAY_INT)
    after = s.eval_entry("4.shout()")

    assert not before.ok
    assert declared.ok, declared.diagnostics
    assert after.value == TextValue("i4!")
    assert s.eval_entry("4.display()").value == TextValue("i4")


def test_a_redeclared_instance_supersedes_the_earlier_one_for_dot_calls() -> None:
    s = _session_with_display()
    assert s.eval_entry(_SHOUT).ok
    assert s.eval_entry("let n = 4").ok

    redeclared = s.eval_entry('instance Display[int]\n  def display(self) = "new"')

    assert redeclared.ok, redeclared.diagnostics
    assert s.eval_entry("n.shout()").value == TextValue("new!")


def test_a_redeclared_trait_hides_the_methods_of_the_old_one_from_concrete_receivers() -> None:
    s = _session_with_display()
    assert s.eval_entry(_SHOUT).ok
    assert s.eval_entry(_DISPLAY).ok
    assert s.eval_entry(_DISPLAY_INT).ok

    called = s.eval_entry("4.shout()")

    assert not called.ok


def test_a_redeclared_trait_hides_its_methods_from_concrete_receivers_without_new_instances() -> (
    None
):
    s = _session_with_display()
    assert s.eval_entry(_SHOUT).ok
    assert s.eval_entry("def g[A]{Display[A]}(x: A) -> text = display(x)").ok
    assert s.eval_entry("4.shout()").ok

    assert s.eval_entry("trait Display[A]\n  def other(self) -> text").ok

    assert not s.eval_entry("4.shout()").ok
    assert not s.eval_entry("1.display()").ok
    assert s.eval_entry("g(1)").value == TextValue("i1")


def test_a_record_replacing_a_trait_hides_its_methods_from_concrete_receivers() -> None:
    s = _session_with_display()
    assert s.eval_entry(_SHOUT).ok
    assert s.eval_entry("def retained(x: int) -> text = x.shout()").ok
    assert s.eval_entry("4.shout()").value == TextValue("i4!")

    record = "record Display\n  value: int"
    assert s.eval_entry(f"let boom = [1][9]\n{record}").error is not None
    assert s.eval_entry("4.shout()").value == TextValue("i4!")

    assert s.eval_entry(record).ok
    assert not s.eval_entry("4.shout()").ok
    assert not s.eval_entry("4.display()").ok
    assert s.eval_entry("retained(4)").value == TextValue("i4!")

    assert s.eval_entry(_DISPLAY).ok
    assert s.eval_entry(_DISPLAY_INT).ok
    assert s.eval_entry("4.display()").value == TextValue("i4")
    assert not s.eval_entry("4.shout()").ok


def test_operator_named_members_are_declared_and_used_across_entries() -> None:
    s = repl_session()
    entries = [
        "trait Cat[A]\n  def +++(self, other: A) -> A",
        "instance Cat[int]\n  def +++(self, other) = self * 10 + other",
        "infixl +++ at 5",
        "def Cat::<<>>(self, other: Self) -> Self = other +++ self",
    ]

    assert all(s.eval_entry(entry).ok for entry in entries)
    assert s.eval_entry("1 +++ 2").value == IntValue(12)
    assert s.eval_entry("Cat::+++(3, 4)").value == IntValue(34)
    assert s.eval_entry("Cat::<<>>(3, 4)").value == IntValue(43)


def test_a_member_named_after_a_builtin_exception_does_not_shadow_its_constructor() -> None:
    s = repl_session()
    entries = [
        "trait Cast[A]\n  def Abort(self) -> int",
        "instance Cast[int]\n  def Abort(self) = self",
    ]

    assert all(s.eval_entry(entry).ok for entry in entries)
    assert s.eval_entry('try\n  raise Abort(message = "boom")\ncatch Abort as e => e.message').ok
    assert s.eval_entry("Cast::Abort(3)").value == IntValue(3)
    assert s.eval_entry("4.Abort()").value == IntValue(4)


_TAG = "record Tag\n  n: int"
_PAIR = "record Pair[A, B]\n  first: A\n  second: B"


def test_an_enum_method_is_not_selected_for_a_member_over_a_redeclared_nested_record() -> None:
    s = repl_session()
    for entry in (_TAG, _PAIR, "enum S[U] = ::Pair[Tag, U]", "def S::m[U](self) -> int = 1"):
        assert s.eval_entry(entry).ok
    assert s.eval_entry("Pair(Tag(1), 2).m()").value == IntValue(1)
    assert s.eval_entry(_TAG).ok

    rejected = s.eval_entry("Pair(Tag(1), 2).m()")

    assert not rejected.ok
    diagnostic = rejected.diagnostics[0]
    assert (diagnostic.line, diagnostic.column) == (1, 1)


def test_a_constructor_pattern_through_an_alias_rejects_a_redeclared_nested_record() -> None:
    s = repl_session()
    for entry in (_TAG, _PAIR, "type TP[U] = Pair[Tag, U]"):
        assert s.eval_entry(entry).ok
    case = "case Pair(Tag(5), 2) of\n  | TP(first, second) => first.n + second"
    assert s.eval_entry(case).value == IntValue(7)
    assert s.eval_entry(_TAG).ok

    rejected = s.eval_entry(case)

    assert not rejected.ok
    assert rejected.diagnostics[0].line == 2


def test_a_failed_entry_declaring_a_trait_leaves_its_methods_unselectable() -> None:
    s = repl_session()

    failed = s.eval_entry(f'{_DISPLAY}\n  def extra(self) -> text\nlet n: int = "x"')
    called = s.eval_entry("4.extra()")

    assert not failed.ok
    assert not called.ok


def test_trait_dispatchers_survive_an_import_initializer_failure(tmp_path: Path) -> None:
    # Distinct resource calls resolve to the same key at runtime.
    (tmp_path / "asset.txt").touch()
    (tmp_path / "alias.txt").symlink_to("asset.txt")
    (tmp_path / "broken.agl").write_text(
        "import std/package::{resource}\n"
        'let boom = {resource("asset.txt"): 1, resource("alias.txt"): 2}\n',
        encoding="utf-8",
    )
    s = repl_session_with_root(tmp_path)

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


def test_a_method_of_a_redeclared_trait_is_selected_only_from_the_new_one() -> None:
    s = repl_session()
    assert s.eval_entry(_DISPLAY).ok
    assert s.eval_entry(_DISPLAY_INT).ok
    assert s.eval_entry("trait Display[A]\n  def other(self) -> text").ok

    old = s.eval_entry("4.display()")

    assert not old.ok


def test_later_entries_supply_what_an_earlier_traits_default_body_renders_with() -> None:
    s = repl_session()
    assert s.eval_entry(
        "trait Named[T]\n"
        "  def name(self) -> text = show(self)\n"
        "  def pick[U](x: U) -> text = show(x)"
    ).ok
    assert s.eval_entry("record Celsius\n  degrees: int").ok
    assert s.eval_entry('instance Show[Celsius]\n  def show(self) = "C"').ok
    assert s.eval_entry("instance Named[Celsius]").ok
    assert s.eval_entry("instance[T] Named[array[T]]\n  def name(self) = show(self[0])").ok

    assert s.eval_entry("Celsius(1).name()").value == TextValue("C")
    assert s.eval_entry("[Celsius(1)].name()").value == TextValue("C")
    built = s.eval_entry("let n: Named[Celsius] = Named()")
    assert built.ok, built.diagnostics
    assert s.eval_entry("n.name(Celsius(1)) ++ n.pick(Celsius(1))").value == TextValue("CC")


def test_bindings_list_named_instances_with_their_heads() -> None:
    s = repl_session()
    assert s.eval_entry("trait Named[T]\n  def name(self) -> text").ok
    assert s.eval_entry('instance plain: Named[int]\n  def name(self) = "p"').ok
    assert s.eval_entry('instance listed[T]: Named[array[T]]\n  def name(self) = "a"').ok

    listed = {name: str(typ) for name, typ, _value in s.bindings()}

    assert listed == {"plain": "Named[int]", "listed": "Named[array[T]]"}


def test_a_live_trait_value_keeps_its_behaviour_when_what_it_uses_is_redefined() -> None:
    s = repl_session()
    for entry in (
        'def helper[T](x: T) -> text = "x"',
        "trait Named[T]\n  def name(self) -> text = helper(self)",
        "record R",
        "let kept: Named[R] = Named()",
        "def use[T](n: Named[T], x: T) -> text = n.name(x)",
        "def helper[T](x: T) -> text = show(x)",
    ):
        assert s.eval_entry(entry).ok, entry

    assert s.eval_entry("use(kept, R()) ++ use(Named::[R](), R())").value == TextValue("xx")

    assert s.eval_entry("trait Named[T]\n  def name(self) -> text = helper(self)").ok
    assert s.eval_entry("let renamed: Named[R] = Named()").ok
    assert s.eval_entry("use(kept, R()) ++ renamed.name(R())").value == TextValue("xR")
