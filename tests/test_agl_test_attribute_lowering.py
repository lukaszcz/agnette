"""Lowering of the ``@test`` and ``@cases`` attributes into the executable."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from agnette.agl import artifact_cache
from agnette.agl.eval.ir_interpreter import lazy_interpreter
from agnette.agl.ir.nodes import IrExpr
from agnette.agl.ir.program import ExecutableProgram
from agnette.agl.lower import module as module_cache
from agnette.agl.pipeline import PipelineDriver
from agnette.agl.semantics.values import (
    ArrayValue,
    DecimalValue,
    IntValue,
    JsonValue,
    RecordValue,
    TextValue,
    Value,
)
from tests._agl_helpers import agl_roots

_ENTRY = "import lib\nprogram def main() -> unit = ()\n"


def _lower(tmp_path: Path, library: str, *, entry: str = _ENTRY) -> ExecutableProgram:
    """Lower *entry* with *library* as the module ``lib`` beside it."""
    (tmp_path / "lib.agl").write_text(library)
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    prepared = PipelineDriver.prepare_program(entry, roots=agl_roots(tmp_path))
    discovery = runtime.discover_programs(prepared)
    assert discovery.diagnostics == ()
    (program,) = discovery.programs
    preflight = runtime.preflight_arguments(prepared, program, compiled=discovery.compiled)
    assert preflight.result.ok
    assert preflight.executable is not None
    return preflight.executable


def _tests(executable: ExecutableProgram) -> dict[str | None, IrExpr | None]:
    """Return the executable's tests by function name."""
    return {
        executable.symbols[symbol].public_name: cases for symbol, cases in executable.tests.items()
    }


def _evaluate(executable: ExecutableProgram, cases: IrExpr | None) -> list[Value]:
    """Return the values the runs of a test with *cases* take."""
    assert cases is not None
    value = lazy_interpreter(executable)().evaluate_constant(cases)
    assert isinstance(value, ArrayValue)
    return list(value.elements)


def _elements(executable: ExecutableProgram, name: str) -> list[Value]:
    """Return the values the runs of test *name* take."""
    return _evaluate(executable, _tests(executable)[name])


def test_tests_map_to_their_cases_and_other_functions_are_absent(tmp_path: Path) -> None:
    executable = _lower(
        tmp_path,
        "record Case\n  name: text\n  n: int\n\n"
        "let hour = 3600\n"
        'let table = [Case("h", hour)]\n\n'
        "@test\ndef plain() -> unit = ()\n\n"
        "@test\n@cases(table)\ndef rows(c: Case) -> unit = ()\n\n"
        "@test\n@cases([hour, 2])\ndef literal(n: int) -> unit = ()\n\n"
        "def helper() -> unit = ()\n",
    )

    tests = _tests(executable)
    assert set(tests) == {"plain", "rows", "literal"}
    assert tests["plain"] is None
    assert _elements(executable, "literal") == [IntValue(3600), IntValue(2)]
    (row,) = _elements(executable, "rows")
    assert isinstance(row, RecordValue)
    assert row.fields["name"] == TextValue("h")


@pytest.mark.parametrize(
    ("param_type", "cases", "expected"),
    [
        ("int", "ints", [IntValue(1), IntValue(2)]),
        ("decimal", "ints", [DecimalValue(Decimal(1)), DecimalValue(Decimal(2))]),
        ("json", "ints", [JsonValue(1), JsonValue(2)]),
        ("decimal", "[1, 2.5]", [DecimalValue(Decimal(1)), DecimalValue(Decimal("2.5"))]),
        ("decimal", "[amount]", [DecimalValue(Decimal(7))]),
        ("json", "[marker, amount]", [JsonValue(1), JsonValue(Decimal(7))]),
    ],
)
def test_case_values_have_the_parameter_type(
    tmp_path: Path, param_type: str, cases: str, expected: list[Value]
) -> None:
    executable = _lower(
        tmp_path,
        "let ints = [1, 2]\nlet amount: decimal = 7\nlet marker: json = 1\n\n"
        f"@test\n@cases({cases})\ndef check(n: {param_type}) -> unit = ()\n",
    )

    values = _elements(executable, "check")
    assert [(type(value), value) for value in values] == [
        (type(value), value) for value in expected
    ]


def test_a_test_in_a_scope_reads_its_scope_constants(tmp_path: Path) -> None:
    executable = _lower(
        tmp_path,
        "scope inner\n"
        "  let cap = 3\n\n"
        "  @test\n  @cases([cap])\n  def check(n: int) -> unit = ()\n"
        "end inner\n",
    )

    (cases,) = executable.tests.values()
    assert _evaluate(executable, cases) == [IntValue(3)]


def test_member_records_widen_to_an_enum_parameter(tmp_path: Path) -> None:
    executable = _lower(
        tmp_path,
        "enum Shape\n  | Square\n      side: int\n  | Circle\n\n"
        "let squares = [Shape::Square(1)]\n\n"
        "@test\n@cases(squares)\ndef check(shape: Shape) -> unit = ()\n",
    )

    (value,) = _elements(executable, "check")
    assert isinstance(value, RecordValue)
    assert value.fields["side"] == IntValue(1)


def test_an_empty_case_array_is_accepted(tmp_path: Path) -> None:
    executable = _lower(tmp_path, "@test\n@cases([])\ndef check(n: int) -> unit = ()\n")

    assert _elements(executable, "check") == []


@pytest.mark.parametrize(
    ("replacement", "expected"),
    [
        ("def check(n: int) -> unit = ()\n", None),
        ("@test\ndef check() -> unit = ()\n", None),
        ("@test\n@cases([3])\ndef check(n: int) -> unit = ()\n", [IntValue(3)]),
    ],
)
def test_a_warm_module_cache_follows_a_change_of_test_attributes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replacement: str,
    expected: list[Value] | None,
) -> None:
    original = "@test\n@cases([1, 2])\ndef check(n: int) -> unit = ()\n"
    served: list[object] = []
    load = module_cache.load

    def spy(key: bytes) -> object:
        served.append(loaded := load(key))
        return loaded

    monkeypatch.setattr(module_cache, "load", spy)
    artifact_cache.clear_retained_artifacts()
    assert _elements(_lower(tmp_path, original), "check") == [IntValue(1), IntValue(2)]

    artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists
    served.clear()
    assert _elements(_lower(tmp_path, original), "check") == [IntValue(1), IntValue(2)]
    assert any(loaded is not None for loaded in served)

    changed = _lower(tmp_path, replacement)

    if expected is not None:
        assert _elements(changed, "check") == expected
    elif replacement.startswith("@test"):
        assert _tests(changed) == {"check": None}
    else:
        assert _tests(changed) == {}
