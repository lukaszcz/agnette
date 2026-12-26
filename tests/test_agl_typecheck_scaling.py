"""Checking a module costs work linear in the number of its declarations and arguments."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from agnette.agm.cli_support.args import CheckArgs
from agnette.agm.commands import check as check_command
from tests.agl.loop_steps import assert_linear


def _records(count: int) -> str:
    return "".join(f"record R{i}\n  a: int\n" for i in range(count))


def _enums(count: int) -> str:
    return "".join(f"enum E{i}\n  | M{i}(x: int)\n  | Q{i}\n" for i in range(count))


def _aliases_and_records(count: int) -> str:
    return "".join(f"type A{i} = int\nrecord R{i}\n  a: int\n" for i in range(count))


def _independent_generic_arguments(count: int) -> str:
    names = [f"T{i}" for i in range(count)]
    params = ", ".join(f"x{i}: {name}, f{i}: ({name}) -> {name}" for i, name in enumerate(names))
    args = ", ".join("named, identity" if i == 0 else "1, identity" for i in range(count))
    return (
        "type Name = int\n"
        "def identity[T](x: T) -> T = x\n"
        f"def many[{', '.join(names)}]({params}) -> int = 1\n"
        f"def call(named: Name) -> int = many({args})\n"
    )


@pytest.mark.parametrize(
    "program", [_records, _enums, _aliases_and_records, _independent_generic_arguments]
)
def test_checking_costs_work_linear_in_the_size_of_the_module(
    program: Callable[[int], str], tmp_path: Path
) -> None:
    def check(count: int) -> None:
        entry = tmp_path / f"module{count}.agl"
        entry.write_text(program(count) + "def r() -> int = 1\n", encoding="utf-8")
        check_command.run(CheckArgs(files=[str(entry)]))

    assert_linear(check, 50)
