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
        executable.symbols[
            executable.functions[test.function_id].function_symbol
        ].public_name: test.cases
        for test in executable.tests.values()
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

    (test,) = executable.tests.values()
    assert _evaluate(executable, test.cases) == [IntValue(3)]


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


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Record every entry the lowered-module cache serves, with no artifact retained yet."""
    entries: list[object] = []
    load = module_cache.load

    def spy(key: bytes) -> object:
        entries.append(entry := load(key))
        return entry

    monkeypatch.setattr(module_cache, "load", spy)
    artifact_cache.clear_retained_artifacts()
    return entries


def _lower_warm(tmp_path: Path, library: str, served: list[object]) -> ExecutableProgram:
    """Lower *library* cold, then again from the disk cache alone."""
    _lower(tmp_path, library)
    artifact_cache.clear_retained_artifacts()  # drop memory only; disk persists
    served.clear()
    executable = _lower(tmp_path, library)
    assert any(entry is not None for entry in served)
    return executable


def test_a_warm_module_cache_keeps_case_values_at_the_parameter_type(
    tmp_path: Path, served: list[object]
) -> None:
    library = "let ints = [1, 2]\n\n@test\n@cases(ints)\ndef check(n: decimal) -> unit = ()\n"

    values = _elements(_lower_warm(tmp_path, library, served), "check")

    assert [type(value) for value in values] == [DecimalValue, DecimalValue]
    assert values == [DecimalValue(Decimal(1)), DecimalValue(Decimal(2))]


@pytest.mark.parametrize(
    ("replacement", "expected"),
    [
        ("def check(n: int) -> unit = ()\n", {}),
        ("@test\ndef check() -> unit = ()\n", {"check": None}),
        ("@test\n@cases([3])\ndef check(n: int) -> unit = ()\n", {"check": [IntValue(3)]}),
    ],
)
def test_a_warm_module_cache_follows_a_change_of_test_attributes(
    tmp_path: Path, served: list[object], replacement: str, expected: dict[str, list[Value] | None]
) -> None:
    original = "@test\n@cases([1, 2])\ndef check(n: int) -> unit = ()\n"
    warm = _lower_warm(tmp_path, original, served)
    assert _elements(warm, "check") == [IntValue(1), IntValue(2)]

    changed = _lower(tmp_path, replacement)

    assert {
        name: None if cases is None else _evaluate(changed, cases)
        for name, cases in _tests(changed).items()
    } == expected
