"""Module-local constant folding over a parsed module's AST alone."""

from __future__ import annotations

import pytest

from agnette.agl.parser.parser import parse_program
from agnette.agl.syntax.module_constants import (
    ConstantKeys,
    FoldFailure,
    ModuleConstants,
)
from agnette.agl.syntax.nodes import Expr, FuncDef, LetDecl, static_items
from tests._agl_helpers import doubling_texts


def _fold(source: str, expression: str, *, scope: str = "") -> str | FoldFailure:
    """Fold *expression*, written at module root inside *scope*, against *source*."""
    prefix = f"scope {scope}\n  " if scope else ""
    suffix = f"\nend {scope}\n" if scope else "\n"
    program = parse_program(f"{source}\n{prefix}let probe = {expression}{suffix}")
    constants = ModuleConstants(program)
    (probe,) = (
        item
        for item in static_items(program.body.items)
        if isinstance(item, LetDecl) and item.name == "probe"
    )
    return constants.fold_text(probe.value, scope_path=(scope,) if scope else ())


def _failing_part(source: str, expression: str) -> str:
    """The part of *expression* that :func:`_fold` rejects."""
    failure = _fold(source, expression)
    assert isinstance(failure, FoldFailure)
    text = f"{source}\nlet probe = {expression}\n"
    return text[failure.span.start_offset : failure.span.end_offset]


def _probe_expr(expression: str) -> Expr:
    """Parse *expression* as a module-root constant's initializer, unchecked.

    Bypasses typecheck entirely, so a syntactically valid but ill-typed
    expression (an undeclared callee) parses fine: :class:`ConstantKeys` is a
    pure structural function over an ``Expr``, documented to answer ``None``
    for a shape it cannot compare, independent of whether the expression
    would type-check.
    """
    program = parse_program(f"let probe = {expression}\nprogram def main() -> unit = ()\n")
    (probe,) = (
        item
        for item in static_items(program.body.items)
        if isinstance(item, LetDecl) and item.name == "probe"
    )
    return probe.value


def test_a_decimal_constant_initialized_by_an_int_folds_as_a_decimal() -> None:
    source = "let zero: decimal = 0\nlet other = zero"

    assert _fold(source, '"%{-zero} %{-other}"') == "-0 -0"


def test_a_long_chain_of_constants_each_naming_the_previous_twice_folds() -> None:
    """Following every reference separately would take 2^64 steps."""
    assert _fold(doubling_texts(), '"<%{t64}>"') == "<>"


class TestConstantKeyNoneCases:
    """``ConstantKeys`` on shapes no real, already-typechecked program reaches.

    Every dict-literal key ``ConstantKeys`` sees in the checker already
    type-checked, so these structural ``None`` cases -- documented as part of
    ``ConstantKeys``'s own contract -- are exercised directly against the
    pure function, with hand-fed callbacks, rather than through a rejected or
    accepted AgL program.
    """

    @staticmethod
    def _key(expr: Expr) -> object:
        return ConstantKeys(
            initializer_for=lambda _node_id: None,
            constructor_ref_for=lambda _ref: None,
            call_binding=lambda _call: None,
        ).key(expr)

    def test_a_call_with_no_comparable_binding_is_none(self) -> None:
        """Neither a constructor nor a constant builtin: no comparable key."""
        assert self._key(_probe_expr("foo(1)")) is None


class TestScalarHoles:
    def test_every_scalar_kind_renders_the_way_it_prints(self) -> None:
        source = 'let name = "ada"\nlet count = 3\nlet ratio = 1.50\nlet precise = true\n'

        folded = _fold(source, '"%{name} %{count} %{ratio} %{precise}"')

        assert folded == "ada 3 1.5 true"

    def test_a_bare_reference_is_its_own_text(self) -> None:
        assert _fold('let prose = "hello"\n', "prose") == "hello"

    def test_a_reference_chain_folds_through(self) -> None:
        source = 'let base = "core"\nlet derived = "%{base}+extra"\n'

        assert _fold(source, '"[%{derived}]"') == "[core+extra]"

    def test_a_negated_number_and_a_negated_bool_fold(self) -> None:
        source = "let offset = -2\nlet shifted = -1.25\nlet off = not true\n"

        assert _fold(source, '"%{offset} %{shifted} %{off}"') == "-2 -1.25 false"

    def test_a_forward_reference_folds(self) -> None:
        """A constant denotes its value, so declaration order does not matter."""
        assert _fold('let later = "tail"\n', '"%{later}"') == "tail"

    def test_an_escaped_hole_stays_literal(self) -> None:
        assert _fold('let name = "ada"\n', r'"\%{name} is %{name}"') == "%{name} is ada"

    def test_a_triple_quoted_template_folds_its_holes(self) -> None:
        source = 'let topic = "scopes"\n'

        assert _fold(source, '"""\n  Read about %{topic}.\n  """') == "Read about scopes."


class TestNameResolution:
    def test_a_scope_region_sees_its_own_members_first(self) -> None:
        source = 'let label = "root"\n\nscope Inner\n  let label = "inner"\nend Inner\n'

        assert _fold(source, '"%{label}"', scope="Inner") == "inner"

    def test_a_scope_region_falls_outward_to_the_module_root(self) -> None:
        source = 'let label = "root"\n'

        assert _fold(source, '"%{label}"', scope="Inner") == "root"

    def test_an_anchored_reference_bypasses_a_nearer_member(self) -> None:
        source = 'let label = "root"\n\nscope Inner\n  let label = "inner"\nend Inner\n'

        assert _fold(source, '"%{::label}"', scope="Inner") == "root"

    def test_a_scope_path_reaches_a_member_from_the_root(self) -> None:
        source = 'scope Inner\n  let label = "inner"\nend Inner\n'

        assert _fold(source, '"%{Inner::label}"') == "inner"

    def test_a_declaration_path_shorthand_declares_into_its_scope(self) -> None:
        source = 'scope Inner\nend Inner\n\nlet Inner::label = "shorthand"\n'

        assert _fold(source, '"%{Inner::label}"') == "shorthand"


@pytest.mark.parametrize(
    ("source", "expression", "part"),
    [
        ("let count = 3", "count", "count"),
        ("import std/config", '"%{/std/config::strict-json}"', "/std/config::strict-json"),
        ("", '"%{missing}"', "missing"),
        ('let a = "%{b}"\nlet b = "%{a}"', '"%{a}"', "a"),
        ('let items = ["a", "b"]', '"%{items}"', '["a", "b"]'),
        ("def size() -> int = 1", '"%{size()}"', "size()"),
        ("var count = 1", '"%{count}"', "count"),
        ("builtin var level: int", '"%{level}"', "level"),
        ("", '"%{1}%${HOME}"', "%${HOME}"),
        ("", '"%{1}%!{1}"', "%!{1}"),
        ("", '"%{1}%!${HOME}"', "%!${HOME}"),
        ("", '"%{-missing}"', "missing"),
        ("", '"%{not missing}"', "missing"),
        ("let flag = true", '"%{-flag}"', "-flag"),
        ("let count = 1", '"%{not count}"', "not count"),
    ],
    ids=[
        "number-as-text",
        "another-module",
        "unknown-name",
        "cycle",
        "container",
        "call",
        "var",
        "builtin-var",
        "environment",
        "quoted-hole",
        "quoted-environment-hole",
        "under-negation",
        "under-not",
        "negated-bool",
        "not-of-a-number",
    ],
)
def test_what_does_not_fold_is_rejected_where_it_stands(
    source: str, expression: str, part: str
) -> None:
    assert _failing_part(source, expression) == part


class TestStaticScopePaths:
    def test_a_static_item_reports_the_scope_that_contains_it(self) -> None:
        program = parse_program(
            "scope Outer\n\n  scope Inner\n    def work() -> unit = ()\n  end Inner\nend Outer\n"
            "\n"
            "program def main() -> unit = ()\n"
        )
        constants = ModuleConstants(program)
        (work,) = (
            item
            for item in static_items(program.body.items)
            if isinstance(item, FuncDef) and item.name == "work"
        )

        assert constants.static_scope_path_of(work.node_id) == ("Outer", "Inner")

    def test_a_node_that_is_not_a_static_item_reports_nothing(self) -> None:
        program = parse_program("program def main() -> unit = ()\n")
        constants = ModuleConstants(program)

        assert constants.static_scope_path_of(-1) is None


def test_a_decimal_constant_never_folds_to_scientific_notation() -> None:
    assert _fold("let big = 100.00\n", '"%{big}"') == "100"
    assert _fold("let small = 0.500\n", '"%{small}"') == "0.5"
