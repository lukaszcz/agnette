"""Visibility and decimal-context contracts for the ``std/math`` module."""

from __future__ import annotations

import decimal

import pytest

from agnette.agl.scope.symbols import AglScopeError
from agnette.agl.typecheck.env import AglTypeError
from tests._agl_helpers import run_program
from tests.agl.module_graph import resolve_and_check_inline_entry


def test_scalar_methods_are_ambient_but_free_functions_require_an_import() -> None:
    resolve_and_check_inline_entry("let _: int = (-3).abs()\nlet _: decimal = 1.25.round(1)\n")

    with pytest.raises(AglScopeError):
        resolve_and_check_inline_entry("sum([1, 2])\n")

    resolve_and_check_inline_entry(
        "import std/math\nlet _: int = math::sum([1, 2])\nlet _: decimal = math::pi + math::e\n",
    )


def test_scalar_method_types_keep_numeric_families_separate() -> None:
    resolve_and_check_inline_entry(
        "import std/array\n"
        "let _: array[int] = [2, 1].sort(fn(left: int, right: int) => left.compare(right))\n"
        "let _: array[decimal] = [2.0, 1.0].sort(\n"
        "  fn(left: decimal, right: decimal) => left.compare(right)\n)\n",
    )

    with pytest.raises(AglTypeError):
        resolve_and_check_inline_entry("1.to-decimal().pow(2.0)\n")


def test_decimal_methods_ignore_an_ambient_python_decimal_context(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with decimal.localcontext() as context:
        context.prec = 3
        context.rounding = decimal.ROUND_UP
        result = run_program(
            "program def main() -> unit =\n"
            "  print((-3.1).floor())\n"
            "  print((-3.1).ceil())\n"
            "  print(2.345.round(2))\n"
            "  print(2.0.sqrt())\n"
            "  print(1.25.pow(3))\n"
        )

    assert result.ok, result.error
    assert capsys.readouterr().out.splitlines() == [
        "-4",
        "-3",
        "2.34",
        "1.414213562373095048801688724",
        "1.953125",
    ]
