"""Trait methods in the REPL: derived methods declared and superseded across entries."""

from __future__ import annotations

from agnette.agl.repl import ReplSession
from agnette.agl.semantics.values import TextValue
from tests.test_agl_repl_session import open_session

_SHOW = "trait Show[A]\n  def show(self) -> text"
_SHOW_INT = 'instance Show[int]\n  def show(self) = "i%{self}"'
_SHOUT = 'def Show::shout(self) -> text = self.show() ++ "!"'
_LOUD = "def loud[A]{Show[A]}(x: A) -> text = x.shout()"


def _session_with_show() -> ReplSession:
    session = open_session()
    assert session.eval_entry(_SHOW).ok
    assert session.eval_entry(_SHOW_INT).ok
    return session


def test_a_derived_method_and_its_caller_are_declared_in_later_entries() -> None:
    s = _session_with_show()

    method = s.eval_entry(_SHOUT)
    caller = s.eval_entry(_LOUD)
    called = s.eval_entry("loud(4)")
    members = s.eval_entry("def shown[A]{Show[A]}(x: A) -> text = x.show()")

    assert method.ok, method.diagnostics
    assert caller.ok, caller.diagnostics
    assert called.value == TextValue("i4!")
    assert members.ok, members.diagnostics
    assert s.eval_entry("shown(5)").value == TextValue("i5")


def test_a_redeclared_derived_method_supersedes_the_earlier_one() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOUT).ok
    assert s.eval_entry(_LOUD).ok

    redeclared = s.eval_entry('def Show::shout(self) -> text = "new"')
    refreshed = s.eval_entry(_LOUD)

    assert redeclared.ok, redeclared.diagnostics
    assert refreshed.ok, refreshed.diagnostics
    assert s.eval_entry("loud(4)").value == TextValue("new")


def test_a_failing_derived_method_entry_leaves_no_declaration() -> None:
    s = _session_with_show()

    failed = s.eval_entry("def Show::shout(self) -> text = 1")
    method = s.eval_entry(_SHOUT)
    caller = s.eval_entry(_LOUD)

    assert not failed.ok
    assert method.ok, method.diagnostics
    assert caller.ok, caller.diagnostics
    assert s.eval_entry("loud(4)").value == TextValue("i4!")


def test_a_redeclared_trait_does_not_inherit_the_derived_methods_of_the_old_one() -> None:
    s = _session_with_show()
    assert s.eval_entry(_SHOUT).ok

    redeclared = s.eval_entry(_SHOW)
    caller = s.eval_entry(_LOUD)

    assert redeclared.ok, redeclared.diagnostics
    assert not caller.ok
