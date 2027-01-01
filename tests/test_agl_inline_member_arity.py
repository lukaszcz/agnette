"""An inline enum member's arity is settled before any field naming it resolves."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.semantics.values import TextValue
from agnette.agl.typecheck.env import AglTypeError
from tests.agl.ir_harness import evaluate_ir_graph, run_inline_ir
from tests.agl.module_graph import resolve_and_check_inline_entry

_ERASING_ALIAS = "type C[a] = text\n"
_GENERIC_ENUM = "enum E[t]\n  | M(x: C[t])\n  | Q(y: t)\n"
_REFERRER = "enum F\n  | A(v: E::M[int])\n  | B\n"


def _run(source: str) -> str:
    result, output = run_inline_ir(source)
    assert result.ok, result.diagnostics
    return output


def _rejected(source: str) -> tuple[int, str]:
    """Check *source*, expecting a type error; return its line and the source text it spans."""
    with pytest.raises(AglTypeError) as raised:
        resolve_and_check_inline_entry(source)
    span = raised.value.span
    assert span is not None
    return span.start_line, source[span.start_offset : span.end_offset]


@pytest.mark.parametrize("referrer_first", [True, False], ids=("forward", "backward"))
def test_a_member_naming_a_later_or_earlier_alias_parameterized_member_resolves_in_one_module(
    referrer_first: bool,
) -> None:
    declarations = [_REFERRER, _ERASING_ALIAS + _GENERIC_ENUM]
    source = "".join(declarations if referrer_first else declarations[::-1]) + (
        'let f: F = A(v = M(x = "member"))\n'
        "case f of\n"
        "  | A(v = M(x)) => print(x)\n"
        '  | B => print("other")\n'
    )

    assert _run(source) == "member\n"


@pytest.mark.parametrize("referrer", ["entry", "zzz"])
def test_a_member_naming_an_alias_parameterized_member_of_another_module_resolves(
    tmp_path: Path, referrer: str
) -> None:
    modules = {"lib": _ERASING_ALIAS + _GENERIC_ENUM}
    declaration = "enum F\n  | A(v: lib::E::M[int])\n  | B\n"
    if referrer == "zzz":
        modules["zzz"] = "import lib\n" + declaration
        declaration = "import zzz::*\n"
    source = f'import lib\n{declaration}let f = A(v = lib::M(x = "member"))\nlet x = f.v.x'

    assert evaluate_ir_graph(source, modules, tmp_path)["x"] == TextValue("member")


def test_members_naming_each_other_through_arrays_settle_together() -> None:
    source = (
        _ERASING_ALIAS
        + "enum E[t]\n  | M(x: C[t], y: array[G::N[int]])\n  | Q(z: t)\n"
        + "enum G[u]\n  | N(w: array[E::M[int]], v: C[u])\n  | R\n"
        + 'let g: G::N[int] = N(w = [M(x = "inner", y = [])], v = "outer")\n'
        + "print(g.w[0].x)\nprint(g.v)\n"
    )

    assert _run(source) == "inner\nouter\n"


def test_a_member_naming_an_empty_member_of_a_generic_enum_takes_no_type_argument() -> None:
    source = (
        "record A\n  item: F::Item\n"
        "enum E[t]\n  | Empty\n  | Value(value: t)\n"
        "enum F[t]\n  | Item(value: E[t]::Empty)\n  | Other(value: t)\n"
        "let a = A(item = Item(value = Empty()))\n"
        "let empty: E::Empty = a.item.value\n"
        "print(empty)\n"
    )

    assert _run(source) == "E::Empty\n"


def test_a_member_naming_itself_settles() -> None:
    source = (
        _ERASING_ALIAS
        + "enum E[t]\n  | M(x: C[t], y: array[E::M[t]])\n  | Q(z: t)\n"
        + 'let m: E::M[int] = M(x = "outer", y = [M(x = "inner", y = [])])\n'
        + "print(m.y[0].x)\n"
    )

    assert _run(source) == "inner\n"


def test_applied_owner_of_fieldless_member_does_not_capture_parameter() -> None:
    source = (
        "enum E[T]\n  | Empty\n  | Value(value: T)\n"
        "enum F[T]\n  | Item(value: E[T]::Empty)\n"
        "let item: F::Item = Item(value = Empty)\nprint(item.value)"
    )

    assert _run(source) == "E::Empty\n"


def test_a_member_that_keeps_a_parameter_still_requires_its_argument() -> None:
    source = "enum E[t]\n  | M(x: t)\n  | Q\nenum F\n  | A(v: E::M)\n  | B\n()"

    assert _rejected(source) == (5, "E::M")


def test_alias_parameterized_member_requires_type_arguments() -> None:
    source = _ERASING_ALIAS + _GENERIC_ENUM + "enum F\n  | A(v: E::M)\n  | B\n()"

    assert _rejected(source) == (6, "E::M")


def test_a_member_applied_to_too_many_arguments_is_rejected() -> None:
    source = "enum E[t]\n  | M(x: E::Q[int, int])\n  | Q(y: t)\n()"

    assert _rejected(source) == (2, "E::Q[int, int]")
