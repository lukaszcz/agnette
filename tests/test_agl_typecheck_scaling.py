"""Checking a module of many type declarations costs work linear in their number."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.scope.resolver import _first_declared_beneath, _Resolver
from agnette.agl.semantics.types import Type
from agnette.agl.typecheck.alias_flow import AliasFlow
from agnette.agl.typecheck.builder import _TypeBuilder
from agnette.agl.typecheck.env import TypeEnvironment
from agnette.agm.cli_support.args import CheckArgs
from agnette.agm.commands import check as check_command
from tests.agl.instruction_counts import instructions_run_in


def _check(root: Path, name: str, text: str) -> None:
    entry = root / f"{name}.agl"
    entry.write_text(text + "def r() -> int = 1\n", encoding="utf-8")
    check_command.run(CheckArgs(files=[str(entry)]))


def test_the_type_namespace_is_listed_a_constant_number_of_times_per_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listings = 0
    real = TypeEnvironment.non_builtin_type_items

    def counting(self: TypeEnvironment) -> list[tuple[str, Type]]:
        nonlocal listings
        listings += 1
        return real(self)

    monkeypatch.setattr(TypeEnvironment, "non_builtin_type_items", counting)

    def work(records: int) -> int:
        nonlocal listings
        listings = 0
        _check(tmp_path, f"r{records}", "".join(f"record R{i}\n  a: int\n" for i in range(records)))
        return listings

    work(1)  # loads the standard library once, whichever test runs first
    assert work(40) == work(10)


def test_the_scope_layers_of_many_types_are_built_in_linear_work(tmp_path: Path) -> None:
    def work(records: int) -> int:
        return instructions_run_in(
            _Resolver._build_scope_nodes,
            lambda: _check(
                tmp_path, f"s{records}", "".join(f"record R{i}\n  a: int\n" for i in range(records))
            ),
        )

    work(1)  # loads the standard library once, whichever test runs first
    floor = work(1)
    assert work(80) - floor < 2.5 * (work(40) - floor)


def test_releasing_the_inline_member_names_of_many_enums_is_linear_work(tmp_path: Path) -> None:
    def work(enums: int) -> int:
        return instructions_run_in(
            _TypeBuilder._clear_inline_member_names,
            lambda: _check(
                tmp_path,
                f"e{enums}",
                "".join(f"enum E{i}\n  | M{i}(x: int)\n  | Q{i}\n" for i in range(enums)),
            ),
        )

    work(1)  # loads the standard library once, whichever test runs first
    floor = work(1)
    assert work(80) - floor < 2.5 * (work(40) - floor)


def test_independent_generic_arguments_do_not_scan_the_whole_alias_region(tmp_path: Path) -> None:
    def work(pairs: int) -> int:
        names = [f"T{i}" for i in range(pairs)]
        params = ", ".join(f"x{i}: {t}, f{i}: ({t}) -> {t}" for i, t in enumerate(names))
        args = ", ".join("named, identity" if i == 0 else "1, identity" for i in range(pairs))
        source = (
            "type Name = int\n"
            "def identity[T](x: T) -> T = x\n"
            f"def many[{', '.join(names)}]({params}) -> int = 1\n"
            f"def call(named: Name) -> int = many({args})\n"
        )
        return instructions_run_in(AliasFlow._fed, lambda: _check(tmp_path, f"fed{pairs}", source))

    work(1)
    assert work(40) < 3 * work(20)


def test_pairing_many_aliases_with_the_declarations_beneath_them_is_linear_work(
    tmp_path: Path,
) -> None:
    def work(pairs: int) -> int:
        return instructions_run_in(
            _first_declared_beneath,
            lambda: _check(
                tmp_path,
                f"a{pairs}",
                "".join(f"type A{i} = int\nrecord R{i}\n  a: int\n" for i in range(pairs)),
            ),
        )

    work(1)  # loads the standard library once, whichever test runs first
    floor = work(1)
    assert work(80) - floor < 2.5 * (work(40) - floor)
