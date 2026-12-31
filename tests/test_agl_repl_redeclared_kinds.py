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
