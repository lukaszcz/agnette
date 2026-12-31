"""Parsing of explicit evidence `f::{d, _}`: the AST it builds and the forms it is rejected in."""

from __future__ import annotations

import pytest

from agnette.agl.parser import AglSyntaxError
from agnette.agl.parser.parser import parse_program
from agnette.agl.syntax.nodes import (
    Call,
    EvidenceApply,
    Expr,
    FieldAccess,
    FuncDef,
    TypeApply,
    VarRef,
)
from agnette.agl.syntax.visitor import SyntaxNode, walk


def body(source: str) -> Expr:
    """Parse *source* as the body of a function and return it."""
    item = parse_program(f"def f() -> int = {source}".strip()).body.items[0]
    assert isinstance(item, FuncDef)
    assert item.body is not None
    return item.body


def names(entries: tuple[Expr | None, ...]) -> list[str | None]:
    """Return the variable name of each entry, ``None`` for a hole."""
    return [
        None if entry is None else entry.name
        for entry in entries
        if entry is None or isinstance(entry, VarRef)
    ]


class TestEvidenceParsing:
    def test_a_call_carries_its_evidence(self) -> None:
        call = body("g::{d}(x)")
        assert isinstance(call, Call)
        assert isinstance(call.callee, VarRef) and call.callee.name == "g"
        assert names(call.evidence) == ["d"]
        assert call.type_args == ()
        assert len(call.args) == 1

    def test_evidence_follows_type_arguments(self) -> None:
        call = body("g::[int, text]::{d, e}(x)")
        assert isinstance(call, Call)
        assert len(call.type_args) == 2
        assert names(call.evidence) == ["d", "e"]

    def test_a_hole_is_none(self) -> None:
        call = body("g::{_, d, _}(x)")
        assert isinstance(call, Call)
        assert names(call.evidence) == [None, "d", None]

    def test_an_entry_is_any_expression(self) -> None:
        call = body("g::{h(s), (a)}(x)")
        assert isinstance(call, Call)
        applied, plain = call.evidence
        assert isinstance(applied, Call) and names(applied.args) == ["s"]
        assert names([plain]) == ["a"]

    def test_a_trailing_comma_is_allowed(self) -> None:
        call = body("g::{d,}(x)")
        assert isinstance(call, Call)
        assert names(call.evidence) == ["d"]

    def test_a_member_call_carries_evidence_on_the_call(self) -> None:
        call = body("o.g::{d}(x)")
        assert isinstance(call, Call)
        assert isinstance(call.callee, FieldAccess)
        assert names(call.evidence) == ["d"]

    def test_a_juxtaposed_call_carries_evidence(self) -> None:
        call = body("g::{d} x")
        assert isinstance(call, Call)
        assert names(call.evidence) == ["d"]
        assert len(call.args) == 1

    def test_without_a_call_it_is_an_evidence_application(self) -> None:
        node = body("g::{d, _}")
        assert isinstance(node, EvidenceApply)
        assert isinstance(node.expr, VarRef)
        assert names(node.entries) == ["d", None]

    def test_only_the_bare_underscore_is_the_hole(self) -> None:
        node = body("g::{_, m::_}")
        assert isinstance(node, EvidenceApply)
        assert names(node.entries) == [None, "_"]

    def test_an_evidence_application_wraps_type_arguments(self) -> None:
        node = body("g::[int]::{d}")
        assert isinstance(node, EvidenceApply)
        assert isinstance(node.expr, TypeApply)
        assert isinstance(node.expr.expr, VarRef) and node.expr.expr.name == "g"
        assert names(node.entries) == ["d"]

    def test_parentheses_around_an_evidence_application_are_transparent(self) -> None:
        call = body("(g::{d})(x)")
        assert isinstance(call, Call)
        assert names(call.evidence) == ["d"]

    def test_a_qualified_callee_keeps_its_qualifier(self) -> None:
        call = body("m::g::{d}(x)")
        assert isinstance(call, Call)
        assert isinstance(call.callee, VarRef) and call.callee.qualifier is not None
        assert names(call.evidence) == ["d"]

    def test_walk_visits_the_entries(self) -> None:
        seen: list[str] = []

        def visit(node: SyntaxNode) -> None:
            if isinstance(node, VarRef):
                seen.append(node.name)

        walk(body("g::{d, _, e}(x)"), visit)
        assert seen == ["g", "x", "d", "e"]
        seen.clear()
        walk(body("g::{d}"), visit)
        assert seen == ["g", "d"]

    @pytest.mark.parametrize(
        "source",
        ("g::{}(x)", "g::{d}::[int](x)", "g::{d}::{e}(x)", "g::{d}::{e}", "g::{,d}(x)"),
    )
    def test_malformed_evidence_is_a_syntax_error(self, source: str) -> None:
        with pytest.raises(AglSyntaxError):
            body(source)
