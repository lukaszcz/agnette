"""Instances in the REPL: declared in one entry, used and superseded in later ones."""

from __future__ import annotations

import pytest

from agnette.agl.repl import ReplSession
from agnette.agl.semantics.values import IntValue, TextValue
from tests.test_agl_repl_session import open_session

_SHOW = "trait Show[A]\n  def show(x: A) -> text"
_SHOW_INT = 'instance show-int: Show[int]\n  def show(x) = "i%{x}"'
_SHOW_ARRAY = (
    'instance show-array[A]{c: Show[A]}: Show[array[A]]\n  def show(x) = "[" ++ c.show(x[0]) ++ "]"'
)


def _session_with_show() -> ReplSession:
    session = open_session()
    assert session.eval_entry(_SHOW).ok
    return session


def test_named_instances_persist_across_entries() -> None:
    s = _session_with_show()

    declared = s.eval_entry(_SHOW_INT)
    parameterised = s.eval_entry(_SHOW_ARRAY)
    plain = s.eval_entry("show-int.show(3)")
    composed = s.eval_entry("show-array::{show-int}.show([4])")

    assert declared.ok, declared.diagnostics
    assert declared.kind == "declaration"
    assert parameterised.ok, parameterised.diagnostics
    assert plain.value == TextValue("i3")
    assert composed.value == TextValue("[i4]")


def test_a_root_binding_reads_an_instance_declared_earlier() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT).ok

    bound = s.eval_entry("let shown = show-int.show(5)")
    read = s.eval_entry("shown")

    assert bound.ok, bound.diagnostics
    assert read.value == TextValue("i5")


def test_an_instance_value_reads_an_earlier_binding_and_instance() -> None:
    s = _session_with_show()
    assert s.eval_entry("let base = 10").ok
    assert s.eval_entry(_SHOW_INT).ok

    lifted = s.eval_entry(
        "instance def lifted: Show[text] = Show(show = fn(x: text) => show-int.show(1) ++ x)"
    )
    big = s.eval_entry(
        'instance def big: Show[decimal] = Show(show = fn(x: decimal) => "%{x + base}")'
    )

    assert lifted.ok, lifted.diagnostics
    assert big.ok, big.diagnostics
    assert s.eval_entry('lifted.show("!")').value == TextValue("i1!")
    assert s.eval_entry("big.show(1.5)").value == TextValue("11.5")


def test_a_redeclared_named_instance_supersedes_the_earlier_one() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT).ok
    assert s.eval_entry(_SHOW_ARRAY).ok

    redeclared = s.eval_entry('instance show-int: Show[int]\n  def show(x) = "new%{x}"')

    assert redeclared.ok, redeclared.diagnostics
    assert s.eval_entry("show-int.show(1)").value == TextValue("new1")
    assert s.eval_entry("show-array::{show-int}.show([2])").value == TextValue("[new2]")


def test_an_unnamed_instance_is_declared_and_redeclared() -> None:
    s = _session_with_show()

    first = s.eval_entry('instance Show[int]\n  def show(x) = "a"')
    second = s.eval_entry('instance Show[int]\n  def show(x) = "b"')
    context = s.eval_entry('instance[A]{Show[A]} Show[array[A]]\n  def show(x) = "c"')

    assert first.ok, first.diagnostics
    assert second.ok, second.diagnostics
    assert context.ok, context.diagnostics
    assert s.eval_entry("1 + 1").value == IntValue(2)


def test_a_failing_instance_entry_leaves_no_declaration() -> None:
    s = _session_with_show()

    failed = s.eval_entry("instance show-int: Show[int]\n  def show(x) = x")
    later = s.eval_entry(_SHOW_INT)

    assert not failed.ok
    assert later.ok, later.diagnostics
    assert s.eval_entry("show-int.show(6)").value == TextValue("i6")


def test_an_instance_initialised_before_a_runtime_failure_is_kept() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT).ok

    failed = s.eval_entry(
        'instance show-int: Show[int]\n  def show(x) = "new%{x}"\nlet boom = [1][9]'
    )

    assert not failed.ok
    assert s.eval_entry("show-int.show(1)").value == TextValue("new1")


def test_an_instance_not_initialised_before_a_runtime_failure_keeps_the_earlier_one() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT).ok

    failed = s.eval_entry(
        'let boom = [1][9]\ninstance show-int: Show[int]\n  def show(x) = "new%{x}"'
    )

    assert not failed.ok
    assert s.eval_entry("show-int.show(1)").value == TextValue("i1")
    assert s.eval_entry(_SHOW_INT).ok


def test_an_instance_value_reading_itself_is_rejected() -> None:
    s = _session_with_show()

    rejected = s.eval_entry("instance def c: Show[text] = c")

    assert not rejected.ok
    assert rejected.diagnostics


def test_an_instance_of_a_record_declared_after_a_failure_is_not_kept() -> None:
    s = open_session()
    assert s.eval_entry('trait D[A]\n  def d(x: A) -> text = "dflt"').ok

    failed = s.eval_entry("instance sr: D[R]\nlet boom = [1][9]\nrecord R\n  v: int")
    kept = s.eval_entry("sr")
    redeclared = s.eval_entry("record R\n  w: text")

    assert not failed.ok
    assert not kept.ok
    assert redeclared.ok, redeclared.diagnostics
    assert s.eval_entry("instance sr: D[R]").ok


def test_an_instance_of_an_array_of_a_record_declared_after_a_failure_is_not_kept() -> None:
    s = open_session()
    assert s.eval_entry('trait D[A]\n  def d(x: A) -> text = "dflt"').ok

    failed = s.eval_entry("instance sr: D[array[R]]\nlet boom = [1][9]\nrecord R\n  v: int")

    assert not failed.ok
    assert not s.eval_entry("sr").ok


def test_a_value_binding_supersedes_an_instance_of_its_name() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT).ok

    rebound = s.eval_entry("let show-int = 1")
    again = s.eval_entry('instance Show[int]\n  def show(x) = "u"')

    assert rebound.ok, rebound.diagnostics
    assert again.ok, again.diagnostics


def test_a_function_supersedes_an_instance_of_its_name() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT).ok

    redefined = s.eval_entry("def show-int() -> int = 1")
    again = s.eval_entry('instance other: Show[int]\n  def show(x) = "o"')

    assert redefined.ok, redefined.diagnostics
    assert again.ok, again.diagnostics


def test_a_binding_not_initialised_before_a_runtime_failure_keeps_the_instance() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT).ok

    failed = s.eval_entry("let boom = [1][9]\nlet show-int = 1")

    assert not failed.ok
    assert s.eval_entry("show-int.show(1)").value == TextValue("i1")


def test_a_binding_initialised_before_a_runtime_failure_supersedes_the_instance() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_INT).ok

    failed = s.eval_entry("let show-int = 1\nlet boom = [1][9]")
    again = s.eval_entry('instance Show[int]\n  def show(x) = "u"')

    assert not failed.ok
    assert again.ok, again.diagnostics


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param("instance def c: Show[text] = Show(show = c.show)", id="member-read"),
        pytest.param("instance def c: Show[text] = id(c)", id="call"),
        pytest.param("let k = c\ninstance def c: Show[text] = k", id="through-binding"),
        pytest.param(
            "instance def a: Show[text] = b\ninstance def b: Show[text] = a", id="two-instances"
        ),
    ],
)
def test_an_instance_value_reading_itself_through_any_route_is_rejected(entry: str) -> None:
    s = _session_with_show()
    assert s.eval_entry("def id[T](x: T) -> T = x").ok

    rejected = s.eval_entry(entry)

    assert not rejected.ok
    assert rejected.diagnostics
    assert s.eval_entry('instance c: Show[text]\n  def show(x) = "ok"').ok


def test_an_instance_value_reads_an_instance_declared_later_in_its_entry() -> None:
    s = _session_with_show()
    assert s.eval_entry("trait Both[A] extends Show[A]\n  def both(x: A) -> text").ok

    declared = s.eval_entry(
        'instance def first: Both[text] = Both::{second}(both = fn(x: text) => "b" ++ x)\n'
        'instance def second: Show[text] = Show(show = fn(x: text) => "s" ++ x)'
    )

    assert declared.ok, declared.diagnostics
    assert s.eval_entry('first.show("!") ++ first.both("?")').value == TextValue("s!b?")


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param("let k = c\nlet c = 5", id="value-reads-then-rebinds"),
        pytest.param('def g() -> text = c.show("d")\nlet c = 5', id="function-reads-then-rebinds"),
        pytest.param("let k = c\nvar c = 5", id="var"),
        pytest.param("let k = c\ndef c() -> int = 5", id="function"),
    ],
)
def test_an_entry_may_read_an_instance_and_then_supersede_its_name(entry: str) -> None:
    s = _session_with_show()
    assert s.eval_entry('instance def c: Show[text] = Show(show = fn(x: text) => "c" ++ x)').ok

    superseding = s.eval_entry(entry)

    assert superseding.ok, superseding.diagnostics
    assert s.eval_entry("1 + 1").value == IntValue(2)
    assert s.eval_entry('instance c: Show[text]\n  def show(x) = "again"').ok


_SHOW_USE = "def show-it[A]{Show[A]}(x: A) -> text = show(x)"


def test_an_unnamed_instance_resolves_implicitly_in_later_entries() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_USE).ok
    assert s.eval_entry('instance Show[int]\n  def show(x) = "i%{x}"').ok

    assert s.eval_entry("show-it(1)").value == TextValue("i1")
    later = s.eval_entry('instance Show[text]\n  def show(x) = "t" ++ x')
    assert later.ok, later.diagnostics
    assert s.eval_entry('show-it("a")').value == TextValue("ta")
    assert s.eval_entry("show-it(2)").value == TextValue("i2")


def test_a_parameterised_unnamed_instance_resolves_through_its_context() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_USE).ok
    assert s.eval_entry('instance Show[int]\n  def show(x) = "i%{x}"').ok
    declared = s.eval_entry(
        'instance[A]{Show[A]} Show[array[A]]\n  def show(x) = "[" ++ show(x[0]) ++ "]"'
    )

    assert declared.ok, declared.diagnostics
    assert s.eval_entry("show-it([[3]])").value == TextValue("[[i3]]")


def test_a_redeclared_unnamed_instance_replaces_the_earlier_one_in_resolution() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOW_USE).ok
    assert s.eval_entry('instance Show[int]\n  def show(x) = "a"').ok
    assert s.eval_entry("show-it(1)").value == TextValue("a")

    redeclared = s.eval_entry('instance Show[int]\n  def show(x) = "b"')

    assert redeclared.ok, redeclared.diagnostics
    assert s.eval_entry("show-it(1)").value == TextValue("b")
