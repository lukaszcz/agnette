"""Behavior contracts for field-directed bare pattern names."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.scope.program import resolve_program
from agnette.agl.scope.symbols import AglScopeError, AmbiguousConstructorError
from agnette.agl.semantics.values import BoolValue, IntValue, TextValue
from agnette.agl.typecheck.env import AglTypeError
from agnette.agl.typecheck.program import check_program
from tests.agl.ir_harness import evaluate_ir, evaluate_ir_last, make_graph_from_files
from tests.agl.module_graph import resolve_and_check_inline_entry, resolve_inline_entry


def _check(source: str) -> None:
    resolve_and_check_inline_entry(source)


def _reject_scope(source: str) -> None:
    with pytest.raises(AglScopeError):
        resolve_inline_entry(source)


def _reject_type(source: str) -> None:
    with pytest.raises(AglTypeError):
        _check(source)


def test_top_level_bare_patterns_are_constructor_only() -> None:
    assert evaluate_ir_last(
        "enum Flag\n  | on\nlet on = 1\nlet value: Flag = Flag::on\ncase value of | on => 1"
    ) == IntValue(1)
    _reject_scope("let value = 1\ncase value of | typo => 1")
    _reject_scope(
        "enum Flag\n  | on\nlet typo = 1\nlet value: Flag = Flag::on\ncase value of | typo => 1"
    )


def test_final_classification_restores_outer_value_references() -> None:
    result = evaluate_ir(
        "enum Flag\n  | on\n  | off\n"
        "enum Packet\n  | packet(flag: Flag)\n"
        "let on = 7\nlet value = packet(Flag::on())\n"
        "let result = case value of | packet(on) => on | packet(_) => 0\nresult"
    )
    assert result["result"].value == 7


def test_lowering_uses_selected_binder_slot_for_assignment() -> None:
    result = evaluate_ir(
        "enum Flag\n  | on\n"
        "enum Packet\n  | packet(flag: Flag)\n"
        "var on = 1\nlet item = packet(Flag::on)\n"
        "let result = case item of | packet(on) =>\n"
        "  on := on + 1\n"
        "  on\n"
        "result"
    )

    assert result["result"].value == 2


def test_lowering_uses_selected_constructor_slot_for_calls() -> None:
    result = evaluate_ir(
        "enum Flag\n  | on\n"
        "enum Packet\n  | packet(flag: Flag)\n"
        "let item = packet(Flag::on)\n"
        "let result = case item of | packet(on) => on() == Flag::on\n"
        "result"
    )

    assert result["result"].value is True


def test_nested_names_follow_the_matched_field() -> None:
    assert evaluate_ir_last(
        "enum Flag\n  | on\n  | off\n"
        "enum Packet\n  | packet\n"
        "      first: int\n"
        "      second: int\n"
        "      flag: Flag\n"
        "      label: text\n"
        'let value = packet(1, 2, on(), "ok")\n'
        "case value of | packet(first, second, flag = on, label = label as renamed) => renamed "
        '| _ => ""'
    ) == TextValue("ok")
    _reject_type(
        "enum Packet\n  | packet(first: int, second: int)\n"
        "let value = packet(1, 2)\ncase value of | packet(second, first) => first"
    )
    _reject_type(
        "enum Packet\n  | packet(first: int, second: int)\n"
        "let value = packet(1, 2)\ncase value of | packet(first = second) => second"
    )
    _reject_type(
        "enum Packet\n  | packet(first: int)\n"
        "let value = packet(1)\ncase value of | packet(first = typo) => typo"
    )


@pytest.mark.parametrize("result", [" -> json", ""], ids=["annotated", "inferred"])
def test_bare_binders_must_name_the_matched_field_even_during_inference(result: str) -> None:
    source = (
        "record Box[T]\n"
        "  value: T\n"
        "def decoded(value: json) -> json = value\n"
        f"def read(){result} =\n"
        '  case Box(ask("q")) of\n'
        "    | Box({pattern}) => decoded({binding})\n"
    )
    _check(source.format(pattern="value", binding="value"))
    _check(source.format(pattern="_ as wrong", binding="wrong"))
    _reject_type(source.format(pattern="wrong", binding="wrong"))


def test_nested_constructor_and_binder_clashes_are_field_directed() -> None:
    assert evaluate_ir_last(
        "enum Flag\n  | on\n  | off\n"
        "enum Packet\n  | packet(flag: Flag)\n"
        "let value = packet(on())\ncase value of | packet(on) => 1 | packet(_) => 0"
    ) == IntValue(1)
    assert evaluate_ir_last(
        "enum Other\n  | value\n"
        "enum Packet\n  | packet(value: int)\n"
        "let item = packet(1)\ncase item of | packet(value) => value"
    ) == IntValue(1)
    _reject_type(
        "enum Flag\n  | on\n"
        "enum Packet\n  | packet(on: Flag)\n"
        "let value = packet(on())\ncase value of | packet(on) => 1"
    )
    assert evaluate_ir_last(
        "enum Flag\n  | on\n"
        "enum Packet\n  | packet(on: Flag)\n"
        "let value = packet(on())\ncase value of | packet(on()) => 1"
    ) == IntValue(1)
    assert evaluate_ir_last(
        "enum Flag\n  | on\n"
        "enum Packet\n  | packet(flag: Flag)\n"
        "let value = packet(on())\ncase value of | Packet::packet(flag = Flag::on) => 1"
    ) == IntValue(1)
    assert evaluate_ir_last(
        "enum Flag\n  | on\n"
        "enum Packet\n  | packet(on: Flag)\n"
        "let value = packet(on())\ncase value of | packet(_ as on) => 1"
    ) == IntValue(1)
    assert evaluate_ir_last(
        "enum Flag\n  | on\n"
        "enum Packet\n  | packet(flag: Flag)\n"
        "let value = packet(on())\n(case value of | packet(on) => on) == on"
    ) == BoolValue(True)
    assert evaluate_ir_last(
        "enum Flag\n  | on\n"
        "enum Packet\n  | packet(flag: Flag)\n"
        "let value = packet(on())\n(case value of | packet(on as on) => on) == on"
    ) == BoolValue(True)


_MEMBER_WITH_FIELDS = (
    "enum Flag\n  | on(level: int)\n  | off\n"
    "enum Packet\n  | packet(on: Flag)\n"
    "def probe(value: Packet) -> int =\n"
    "  case value of | packet({pattern}) => 1{rest}\n"
    "let result = [probe(packet(on(3))), probe(packet(off))]\n"
    "result"
)


@pytest.mark.parametrize("pattern", ["on", "on = on"])
def test_a_field_named_like_a_member_with_fields_is_ambiguous(pattern: str) -> None:
    """Bare, the spelling is a binder or a constructor pattern short of its parentheses."""
    _reject_type(_MEMBER_WITH_FIELDS.format(pattern=pattern, rest=""))


@pytest.mark.parametrize(
    ("pattern", "matched"),
    [("on()", [1, 0]), ("Flag::on", [1, 0]), ("_ as on", [1, 1])],
    ids=["constructor", "qualified-constructor", "binder"],
)
def test_a_field_named_like_a_member_with_fields_takes_either_explicit_spelling(
    pattern: str, matched: list[int]
) -> None:
    rest = "" if matched[1] else " | packet(_) => 0"
    result = evaluate_ir(_MEMBER_WITH_FIELDS.format(pattern=pattern, rest=rest))

    assert [item.value for item in result["result"].elements] == matched


def test_constructor_candidate_after_explicit_binder_is_field_directed() -> None:
    result = evaluate_ir(
        "enum Flag\n  | on\n"
        "enum Packet\n  | packet(value: int, flag: Flag)\n"
        "let item = packet(7, on())\n"
        "let result = case item of | packet(_ as on, on) => on\n"
        "result"
    )
    assert result["result"].value == 7
    _reject_type(
        "enum Flag\n  | on\n"
        "enum Packet\n  | packet(value: int, on: int)\n"
        "let item = packet(7, 8)\n"
        "case item of | packet(_ as on, on) => on"
    )


def test_duplicate_binders_and_ambiguous_outer_references_are_rejected() -> None:
    _reject_scope(
        "enum Packet\n  | packet(value: int)\n"
        "let item = packet(1)\ncase item of | packet(value as value) => value"
    )
    with pytest.raises(AmbiguousConstructorError):
        _check(
            "enum Flag\n  | on\nenum Other\n  | on\n"
            "enum Packet\n  | packet(flag: Flag)\n"
            "let item = packet(Flag::on)\ncase item of | packet(on) => on"
        )


def test_cross_module_and_builtin_fields_use_field_directed_classification(tmp_path: Path) -> None:
    graph = make_graph_from_files(
        tmp_path,
        {
            "library": "enum Flag\n  | on\n  | off",
            "entry": (
                "import library::*\n"
                "enum Packet\n  | packet(flag: library::Flag)\n"
                "let on = 7\nlet item = packet(library::Flag::on)\n"
                "case item of | packet(on) => on"
            ),
        },
    )
    check_program(resolve_program(graph))
    assert evaluate_ir_last(
        "enum Holder\n  | holder(agent: Agent)\n"
        'let item = holder(AgentCommand(command = "x"))\n'
        'case item of | holder(AgentCommand(command)) => command | _ => ""'
    ) == TextValue("x")


def test_named_only_pattern_shorthand_uses_the_same_field_rule() -> None:
    assert evaluate_ir_last(
        "enum Packet\n  | packet\n"
        "      @arg-named value: int\n"
        "let item = packet(value = 1)\ncase item of | packet(value) => value"
    ) == IntValue(1)
    _reject_type(
        "enum Flag\n  | on\n"
        "enum Packet\n  | packet\n"
        "      @arg-named on: Flag\n"
        "let item = packet(on = on())\ncase item of | packet(on) => 1"
    )


_RECORD_FIELDS = (
    "record Marker\nrecord Other\ntype Mark = Marker\n"
    "record Point\n  x: int\n"
    "record Holder\n  marker: Marker\n  point: Point\n  count: int\n"
    "let item = Holder(Marker, Point(1), 2)\n"
)


@pytest.mark.parametrize(
    "pattern",
    ["Holder(Marker)", "Holder(Mark)", "Holder(marker = Marker)", "Holder(Mark, point = point)"],
)
def test_a_bare_fieldless_record_matches_a_field_of_its_type(pattern: str) -> None:
    result = evaluate_ir(f"{_RECORD_FIELDS}let result = case item of | {pattern} => 1\nresult")

    assert result["result"].value == 1


@pytest.mark.parametrize(
    "pattern",
    ["Holder(Other)", "Holder(_, Point)", "Holder(_, Marker)", "Holder(count = Marker)"],
    ids=["another-record", "record-with-fields", "another-field's-record", "non-record-field"],
)
def test_a_bare_record_that_cannot_match_its_field_is_rejected(pattern: str) -> None:
    _reject_type(f"{_RECORD_FIELDS}case item of | {pattern} => 1")


def test_a_bare_fieldless_record_repeats_within_one_pattern() -> None:
    assert evaluate_ir_last(
        "record Marker\ntype Mark = Marker\n"
        "record Pair\n  first: Marker\n  second: Marker\n  third: Marker\n  fourth: Marker\n"
        "let item = Pair(Marker, Marker, Marker, Marker)\n"
        "case item of | Pair(Marker, Marker, Mark, Mark) => 1"
    ) == IntValue(1)


def test_a_field_named_like_its_fieldless_record_binds() -> None:
    result = evaluate_ir(
        "record Marker\nrecord Holder\n  Marker: Marker\n"
        "def probe(Marker: int, item: Holder) -> bool =\n"
        "  case item of | Holder(Marker) => Marker == ::Marker\n"
        "let result = probe(7, Holder(Marker))\n"
        "result"
    )

    assert result["result"].value is True
