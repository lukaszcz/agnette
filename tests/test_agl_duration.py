"""``std/time::duration``: the builtin alias of ``decimal`` for a length of time in seconds."""

from __future__ import annotations

from decimal import Decimal

import pytest

from agnette.agl.diagnostics import AglTypeError
from agnette.agl.semantics.values import BoolValue, DecimalValue, TextValue
from tests._agl_helpers import eval_ok, repl_session
from tests.agl.module_graph import resolve_and_check_inline_entry


def _check(source: str, *, default_stdlib: bool = True) -> None:
    resolve_and_check_inline_entry(source, default_stdlib=default_stdlib)


@pytest.mark.parametrize(
    ("expression", "seconds"),
    [
        ("second", "1"),
        ("minute", "60"),
        ("hour", "3600"),
        ("30 * minute", "1800"),
        ("1.5 * hour + second", "5401"),
        ("1800 as duration", "1800"),
    ],
)
def test_a_duration_counts_seconds(expression: str, seconds: str) -> None:
    session = repl_session()
    eval_ok(session, "import std/time::{second, minute, hour}")
    eval_ok(session, f"let d: duration = {expression}")
    number = eval_ok(session, "let n: decimal = d\nn").value
    assert isinstance(number, DecimalValue)
    assert number.value == Decimal(seconds)
    assert eval_ok(session, "d.show()").value == TextValue(seconds)
    assert eval_ok(session, "d as text").value == TextValue(seconds)


def test_a_duration_is_named_in_types_and_messages() -> None:
    session = repl_session()
    eval_ok(session, "import std/time::{minute}")
    eval_ok(session, "let d: duration = 30")

    assert session.type_of("d") == "duration"
    assert session.type_of("minute") == "duration"
    assert session.type_of("30 * minute") == "decimal"
    with pytest.raises(AglTypeError, match=r"got 'duration'"):
        _check("let d: duration = 1\nlet t: text = d\n()\n")
    with pytest.raises(AglTypeError, match=r"expected 'duration'"):
        _check('let d: duration = "soon"\n()\n')


def test_an_int_converts_to_a_duration_that_equals_numbers() -> None:
    session = repl_session()
    eval_ok(session, "let n: int = 300")
    eval_ok(session, "let d: duration = n")

    assert eval_ok(session, "d == 300").value == BoolValue(True)


def test_the_duration_constants_stay_in_std_time() -> None:
    session = repl_session()
    assert not session.eval_entry("minute").ok


def test_duration_names_decimal_without_the_standard_library() -> None:
    _check("let d: duration = 1.5\nlet n: decimal = d\n()\n", default_stdlib=False)


@pytest.mark.parametrize(
    "declaration", ["builtin type duration = int", "builtin type duration[T] = decimal"]
)
def test_a_builtin_duration_must_be_a_plain_alias_of_decimal(declaration: str) -> None:
    with pytest.raises(AglTypeError, match=r"\bduration\b"):
        _check(f"{declaration}\n()\n", default_stdlib=False)
