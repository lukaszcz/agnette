"""A REPL entry redeclaring a type name, as a declaration of any kind."""

from __future__ import annotations

import pytest

from agnette.agl.semantics.values import IntValue, TextValue
from tests._agl_helpers import eval_ok, repl_session


@pytest.mark.parametrize(
    "successor",
    [
        "enum Color | Red | Green",
        "record Color",
        "exception Color",
        "trait Color[A]",
    ],
)
def test_a_member_of_a_superseded_enum_keeps_the_enums_methods(successor: str) -> None:
    session = repl_session()
    eval_ok(session, "enum Color | Red | Blue\ndef Color::code(self) -> int = 7")
    eval_ok(session, "let old = Blue")
    eval_ok(session, successor)

    assert eval_ok(session, "old.code()").value == IntValue(7)


def test_a_name_redeclared_as_another_kind_means_the_new_declaration() -> None:
    session = repl_session()
    for entry, expected in (
        ("record Box\n  size: int\nlet box: Box = Box(1)\nbox.size", IntValue(1)),
        ("type Box = int\nlet box: Box = 2\nbox", IntValue(2)),
        (
            "enum Box | Held(size: int)\nlet box: Box = Held(3)\ncase box of | Held(size) => size",
            IntValue(3),
        ),
        ('type Box = text\nlet box: Box = "four"\nbox', TextValue("four")),
        ("trait Box[A]\n  def size(x: A) -> int\n5", IntValue(5)),
        ("record Box[T]\n  size: T\nlet box: Box[int] = Box(6)\nbox.size", IntValue(6)),
        ("type Box = int\nlet box: Box = 7\nbox", IntValue(7)),
    ):
        assert eval_ok(session, entry).value == expected


@pytest.mark.parametrize("one_entry", [True, False], ids=["one-entry", "two-entries"])
@pytest.mark.parametrize(
    ("declaration", "params", "build"),
    [
        ("record Box\n  size: int", "", "Box(1)"),
        ("enum Box | Held(size: int)", "", "Held(1)"),
        ("exception Box\n  size: int", "", 'Box(1, message = "full")'),
        ("record Box[T]\n  size: T", "[T]", "Box(1)"),
    ],
    ids=["record", "enum", "exception", "generic"],
)
def test_a_superseded_type_keeps_a_method_its_successor_declares_too(
    declaration: str, params: str, build: str, one_entry: bool
) -> None:
    session = repl_session()
    eval_ok(session, f"{declaration}\ndef Box::rank{params}(self) -> int = 1")
    eval_ok(session, f"let old = {build}")
    if one_entry:
        eval_ok(session, f"{declaration}\ndef Box::rank{params}(self) -> int = 2")
    else:
        eval_ok(session, declaration)
        eval_ok(session, f"def Box::rank{params}(self) -> int = 2")

    assert eval_ok(session, "old.rank()").value == IntValue(1)
    assert eval_ok(session, f"({build}).rank()").value == IntValue(2)

    eval_ok(session, f"def Box::rank{params}(self) -> int = 3")
    assert eval_ok(session, "old.rank()").value == IntValue(1)
    assert eval_ok(session, f"({build}).rank()").value == IntValue(3)


def test_a_failed_redeclaration_leaves_both_generations_their_methods() -> None:
    session = repl_session()
    eval_ok(session, "record Box\ndef Box::rank(self) -> int = 1")
    eval_ok(session, "let old = Box()")
    eval_ok(session, "record Box\ndef Box::rank(self) -> int = 2")
    assert not session.eval_entry("def Box::rank(self) -> int = 3\n1 // 0").ok
    assert not session.eval_entry('def Box::rank(self) -> int = "three"').ok

    assert eval_ok(session, "old.rank()").value == IntValue(1)
    assert eval_ok(session, "Box().rank()").value == IntValue(2)


def test_a_method_stays_replaceable_after_an_entry_redeclaring_its_type_is_rejected() -> None:
    session = repl_session()
    eval_ok(session, "record Box\ndef Box::rank(self) -> int = 1")
    eval_ok(session, "let box = Box()")
    assert not session.eval_entry(
        'record Box\ndef Box::rank(self) -> int = 2\nlet wrong: int = "x"'
    ).ok
    assert eval_ok(session, "box.rank()").value == IntValue(1)

    eval_ok(session, "def Box::rank(self) -> int = 3")
    assert eval_ok(session, "box.rank()").value == IntValue(3)
