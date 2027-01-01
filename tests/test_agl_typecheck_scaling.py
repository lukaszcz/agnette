"""Checking a module costs work linear in the number of its declarations and arguments."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from agnette.agl.semantics.values import ArrayValue, IntValue
from agnette.agm.cli_support.args import CheckArgs
from agnette.agm.commands import check as check_command
from tests.agl.ir_harness import evaluate_ir, lower_inline_ir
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


def _reads_of_every_field(count: int) -> str:
    fields = "".join(f"  f{i}: int\n" for i in range(count))
    reads = "".join(f"  let v{i} = wide.f{i}\n" for i in range(count))
    return f"record Wide\n{fields}\ndef read(wide: Wide) -> unit =\n{reads}  ()\n"


def _values_of_every_member(count: int) -> str:
    members = "".join(f"  | M{i}(x: int)\n" for i in range(count))
    values = "".join(f"  let v{i}: Wide = M{i}({i})\n" for i in range(count))
    return f"enum Wide\n{members}\ndef build() -> unit =\n{values}  ()\n"


@pytest.mark.parametrize("program", [_reads_of_every_field, _values_of_every_member])
def test_using_every_part_of_a_type_costs_work_linear_in_their_number(
    program: Callable[[int], str],
) -> None:
    assert_linear(lambda count: lower_inline_ir(program(count)), 20)


def test_evidence_shared_by_both_arguments_of_every_nested_type_is_built_once() -> None:
    """Unfolded, the evidence doubles with each level: work on every copy would never end."""
    depth = 40

    def nested(name: str) -> str:
        return f"type {name}0 = int\n" + "".join(
            f"type {name}{level + 1} = Two[{name}{level}, {name}{level}]\n"
            for level in range(depth)
        )

    source = (
        "record Two[A, B]\n  a: int\n\n"
        "trait Depth[A]\n  def depth(x: array[A]) -> int\n\n"
        "instance Depth[int]\n  def depth(x) = 0\n\n"
        "instance[A, B]{Depth[A], Depth[B]} Depth[Two[A, B]]\n"
        "  def depth(x) = 1 + Depth::depth::[A]([])\n\n"
        f"{nested('Left')}{nested('Right')}\n"
        "def depth-of[A]{Depth[A]}() -> int = Depth::depth::[A]([])\n\n"
        f"let depths = [depth-of::[Left{depth}](), depth-of::[Right{depth}]()]\n"
    )

    assert evaluate_ir(source)["depths"] == ArrayValue([IntValue(depth), IntValue(depth)])


def test_inference_relates_parts_shared_by_nested_types_once() -> None:
    """Unfolded, the types double with each level: work on every copy would never end."""
    depth = 40
    source = (
        "record Two[A, B]\n  a: int\n\n"
        "def both[A](x: A) -> Two[A, A] = Two(7)\n\n"
        "let x0 = 0\n"
        + "".join(f"let x{level + 1} = both(x{level})\n" for level in range(depth))
        + f"let result = x{depth}.a\n"
    )

    assert evaluate_ir(source)["result"] == IntValue(7)
