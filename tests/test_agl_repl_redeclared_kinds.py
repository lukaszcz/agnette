"""A REPL entry redeclaring a type name, as a declaration of any kind."""

from __future__ import annotations

from pathlib import Path

from agnette.agl.semantics.values import ArrayValue, IntValue, TextValue
from tests._agl_helpers import eval_ok, repl_session
from tests._repl_histories import History, assert_histories


def test_a_member_of_a_superseded_enum_keeps_the_enums_methods(tmp_path: Path) -> None:
    assert_histories(
        tmp_path,
        {
            successor: History(
                (
                    "enum Color | Red | Blue\ndef Color::code(self) -> int = 7",
                    "let old = Color::Blue",
                    successor,
                ),
                {"old.code()": IntValue(7)},
            )
            for successor in (
                "enum Color | Red | Green",
                "record Color",
                "exception Color",
                "trait Color[A]",
            )
        },
    )


def test_a_name_redeclared_as_another_kind_means_the_new_declaration() -> None:
    session = repl_session(default_stdlib=False)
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


def test_a_superseded_type_keeps_a_method_its_successor_declares_too(tmp_path: Path) -> None:
    histories = {}
    for declaration, params, build in (
        ("record Box\n  size: int", "", "Box(1)"),
        ("enum Box | Held(size: int)", "", "Held(1)"),
        ("exception Box\n  size: int", "", 'Box(1, message = "full")'),
        ("record Box[T]\n  size: T", "[T]", "Box(1)"),
    ):
        method = f"def Box::rank{params}(self) -> int ="
        ranks = f"let {{}} = [old.rank(), ({build}).rank()]"
        for redeclared in (
            (f"{declaration}\n{method} 2",),
            (declaration, f"{method} 2"),
        ):
            histories[f"{declaration}, in {len(redeclared)} entries"] = History(
                (
                    f"{declaration}\n{method} 1",
                    f"let old = {build}",
                    *redeclared,
                    ranks.format("after"),
                    f"{method} 3",
                    ranks.format("later"),
                ),
                {
                    "after": ArrayValue([IntValue(1), IntValue(2)]),
                    "later": ArrayValue([IntValue(1), IntValue(3)]),
                },
            )
    assert_histories(tmp_path, histories)


def test_a_failed_redeclaration_leaves_both_generations_their_methods() -> None:
    session = repl_session(default_stdlib=False)
    eval_ok(session, "record Box\ndef Box::rank(self) -> int = 1")
    eval_ok(session, "let old = Box()")
    eval_ok(session, "record Box\ndef Box::rank(self) -> int = 2")
    assert not session.eval_entry("def Box::rank(self) -> int = 3\n1 // 0").ok
    assert not session.eval_entry('def Box::rank(self) -> int = "three"').ok

    assert eval_ok(session, "old.rank()").value == IntValue(1)
    assert eval_ok(session, "Box().rank()").value == IntValue(2)


def test_a_method_stays_replaceable_after_an_entry_redeclaring_its_type_is_rejected() -> None:
    session = repl_session(default_stdlib=False)
    eval_ok(session, "record Box\ndef Box::rank(self) -> int = 1")
    eval_ok(session, "let box = Box()")
    assert not session.eval_entry(
        'record Box\ndef Box::rank(self) -> int = 2\nlet wrong: int = "x"'
    ).ok
    assert eval_ok(session, "box.rank()").value == IntValue(1)

    eval_ok(session, "def Box::rank(self) -> int = 3")
    assert eval_ok(session, "box.rank()").value == IntValue(3)
