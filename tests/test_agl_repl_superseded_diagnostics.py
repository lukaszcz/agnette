"""REPL diagnostics spell a superseded declaration apart from the one that replaced it."""

from __future__ import annotations

import pytest

from agnette.agl.repl import ReplSession
from tests.test_agl_repl_session import open_session

# Per kind: the declaration, a definition typed by it, then a use of that definition that
# the redeclared name must reject.
_KINDS = {
    "record": (
        "record P\n  x: int",
        "def make() -> P = P(x = 1)",
        "def use() -> P = make()",
    ),
    "enum": ("enum P = A | B", "def make() -> P = A", "def use() -> P = make()"),
    "exception": (
        "exception P extends Exception",
        'def make() -> P = P(message = "m")',
        "def use() -> P = make()",
    ),
    "trait": (
        "trait P[A]\n  def show(x: A) -> text",
        'def make() -> P[int] = P(show = fn(x: int) => "s")',
        "def use() -> P[int] = make()",
    ),
}


def _error(session: ReplSession, entry: str) -> str:
    result = session.eval_entry(entry)
    assert not result.ok
    return "\n".join(diagnostic.message for diagnostic in result.diagnostics)


@pytest.mark.parametrize("kind", _KINDS)
def test_a_superseded_declaration_is_spelled_apart_from_its_successor(kind: str) -> None:
    declaration, make, use = _KINDS[kind]
    session = open_session()
    for entry in (declaration, make, declaration):
        assert session.eval_entry(entry).ok

    message = _error(session, use)

    assert "P#1" in message
    assert message.count("P#1") == 1


def test_each_superseded_generation_is_spelled_distinctly() -> None:
    declaration, make, use = _KINDS["record"]
    session = open_session()
    for entry in (declaration, make, declaration, "def again() -> P = P(x = 2)", declaration):
        assert session.eval_entry(entry).ok

    first = _error(session, use)
    second = _error(session, "def use-again() -> P = again()")

    assert "P#1" in first
    assert "P#2" in second


def test_a_declaration_is_spelled_plainly_when_nothing_supersedes_it() -> None:
    session = open_session()
    for entry in ("record P\n  x: int", "def make() -> P = P(x = 1)"):
        assert session.eval_entry(entry).ok

    assert "#" not in _error(session, "def use() -> int = make()")


def test_a_receiver_no_instance_could_match_is_reported_as_having_no_instance() -> None:
    session = open_session()
    for entry in (
        "trait Show[A]\n  def show(self) -> text",
        'instance Show[int]\n  def show(self) = "i"',
        'def Show::shout(self) -> text = self.show() ++ "!"',
        "def empty[T]() -> array[T] = []",
    ):
        assert session.eval_entry(entry).ok

    message = _error(session, "empty().shout()").lower()

    assert "no instance" in message
    assert "array[_]" in message
    assert "not known yet" not in message
    assert "inference-var" not in message


def test_a_type_not_known_yet_is_spelled_as_a_wildcard() -> None:
    session = open_session()
    assert session.eval_entry("def first[T](xs: array[T]) -> T = xs[0]").ok

    message = _error(session, "first([]) == 1")

    assert "inference-var" not in message
    assert "'_'" in message
