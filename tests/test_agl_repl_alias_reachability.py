"""Retained aliases expose the same constructors to entries and match witnesses."""

from __future__ import annotations

import re

import pytest

from agnette.agl.diagnostics import AglTypeError, HiddenMemberError
from agnette.agl.matchcompile.diagnostics import NonExhaustiveMatchError
from agnette.agl.repl.session import ReplSession
from agnette.agl.semantics.values import IntValue, RecordValue


@pytest.mark.parametrize("alias", ["type C = E", "type K = E\ntype C = K"])
@pytest.mark.parametrize(
    ("opening", "changes", "reachable"),
    [
        ("use s::*", ("use s::* hiding E::A",), False),
        ("use s::* hiding E::A", ("use s::*",), True),
        ("use s::*", ("enum E = A | B", "use s::* hiding E::A"), True),
        (
            "use s::* hiding E::A",
            ("scope t\n  enum E = A | B\nend t", "use t::*", "use s::*"),
            False,
        ),
        ("use s::*", ("use C::*\nuse s::* hiding E::A",), False),
    ],
    ids=["narrowing", "widening", "shadow-freeze", "ambiguity-freeze", "use-horizon"],
)
def test_retained_alias_witness_is_writable(
    alias: str, opening: str, changes: tuple[str, ...], reachable: bool
) -> None:
    session = ReplSession(default_stdlib=False)
    for entry in (
        "scope s\n  enum E = A | B\nend s",
        opening,
        alias,
        *changes,
    ):
        result = session.eval_entry(entry)
        assert result.ok, result.diagnostics

    if reachable:
        assert session.eval_entry("C::A").ok
    else:
        with pytest.raises(HiddenMemberError):
            session.type_of("C::A")

    incomplete = "def f(v: C) -> int = case v of | C::B => 0"
    result = session.eval_entry(incomplete)
    assert isinstance(result.failure, NonExhaustiveMatchError)
    suggested = re.search(r"missing pattern: (.+)\. Add", str(result.failure))
    assert suggested is not None

    completed = session.eval_entry(f"{incomplete} | {suggested[1]} => 1")
    assert completed.ok, completed.diagnostics
    assert session.eval_entry("f(s::E::A)").value == IntValue(1)
    assert session.eval_entry("f(s::E::B)").value == IntValue(0)


@pytest.mark.parametrize(
    ("target", "construction", "value"),
    [("s::E", "C::A", None), ("s::G[int]", "C::V(value = 4)", IntValue(4))],
)
def test_retained_qualified_alias_and_member_stay_usable_after_a_later_use(
    target: str, construction: str, value: IntValue | None
) -> None:
    session = ReplSession(default_stdlib=False)
    for entry in (
        "scope s\n  enum E = A | B\n  enum G[T] = V(value: T)\nend s",
        f"type C = {target}",
        "enum F = s::E::A",
        "use s::*",
        "def g(v: F) -> int = case v of | A => 1",
    ):
        result = session.eval_entry(entry)
        assert result.ok, result.diagnostics

    constructed = session.eval_entry(construction)
    assert constructed.ok, constructed.diagnostics
    if value is not None:
        assert isinstance(constructed.value, RecordValue)
        assert constructed.value.fields["value"] == value
    assert session.eval_entry("g(A)").value == IntValue(1)


def test_an_alias_of_a_retired_member_may_be_applied() -> None:
    """``E::A`` went with the first ``E``; the alias still names it."""
    session = ReplSession(default_stdlib=False)
    for entry in (
        "enum E = A | B",
        "type P[T] = E::A",
        "enum E = B | C",
        "type Q = P[int]",
        "def f(x: Q) -> int = 1",
    ):
        result = session.eval_entry(entry)
        assert result.ok, result.diagnostics

    with pytest.raises(AglTypeError):
        session.type_of("f(E::B)")


@pytest.mark.parametrize(
    ("first", "second", "construction", "superseding"),
    [
        ("enum Box[T] = V(v: T) | N", "enum Box[T] = W(v: T) | N", "C::V(1)", "C::W(1)"),
        ("record Box[T]\n  v: T", "record Box[T]\n  w: T", "C(v = 1)", "C(w = 1)"),
    ],
    ids=["enum", "record"],
)
def test_an_alias_of_a_superseded_generic_type_keeps_naming_it(
    first: str, second: str, construction: str, superseding: str
) -> None:
    session = ReplSession(default_stdlib=False)
    for entry in (first, "type A[T] = Box[T]", second, "type C = A[int]"):
        result = session.eval_entry(entry)
        assert result.ok, result.diagnostics

    constructed = session.eval_entry(construction).value
    assert isinstance(constructed, RecordValue)
    assert constructed.fields == {"v": IntValue(1)}
    assert session.eval_entry(superseding).failure is not None


def test_an_unknown_member_of_a_superseded_enums_alias_is_answered_with_its_own_members() -> None:
    session = ReplSession(default_stdlib=False)
    for entry in ("enum E = Old | Both", "type P = E", "enum E = New | Both"):
        result = session.eval_entry(entry)
        assert result.ok, result.diagnostics

    message = str(session.eval_entry("P::New").failure)

    assert "'Old'" in message
    assert "'Both'" in message
    assert "'P::Old'" in str(session.eval_entry("Old").failure)


def test_an_enum_injects_the_record_behind_an_earlier_entrys_alias() -> None:
    session = ReplSession(default_stdlib=False)
    for entry in (
        "scope S\n  record R\n    n: int\nend S",
        "type A = S::R",
        "enum E = ::A | B",
        "def f(v: E) -> int = case v of | R(n) => n | B => 0",
    ):
        result = session.eval_entry(entry)
        assert result.ok, result.diagnostics

    assert session.eval_entry("f(R(n = 3))").value == IntValue(3)


@pytest.mark.parametrize(
    ("uses", "reachable"),
    [("use u::C::*\nuse t::*", False), ("use t::*\nuse u::C::*", True)],
    ids=["before-the-ambiguity", "after-the-ambiguity"],
)
def test_a_use_reads_an_earlier_alias_by_the_uses_written_before_it(
    uses: str, reachable: bool
) -> None:
    """``use t::*`` makes the alias's target ambiguous, so it keeps the members it had."""
    session = ReplSession(default_stdlib=False)
    for entry in (
        "scope s\n  enum E = A | B\nend s",
        "scope t\n  enum E = M | N\nend t",
        "use s::*",
        "scope u\n  type C = E\nend u",
        "use s::* hiding E::A",
        uses,
    ):
        result = session.eval_entry(entry)
        assert result.ok, result.diagnostics

    assert session.eval_entry("B").ok
    if reachable:
        assert session.eval_entry("A").ok
    else:
        with pytest.raises(HiddenMemberError):
            session.type_of("A")
