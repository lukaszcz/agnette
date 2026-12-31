"""An alias's owner-qualified members must reach through every alias on its chain.

A chain of aliases reaches every member its innermost link does. A local
``use ... hiding`` is honoured through an alias exactly as it is directly,
whether the alias's target is declared locally or reached through an
imported module, and exactly as it is through an applied (generic) owner.
An undeclared member stays unknown, never hidden, however its owner is spelled.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.diagnostics import AglError, HiddenMemberError
from agnette.agl.scope.symbols import UnknownMemberError, UnknownQualifierError
from tests.agl.qualifier_support import inline_verdict, span_text

_LIBRARIES = {
    "base": "enum Color = Red | Green",
    "m2": "import base\ntype K = base::Color",
    "opt": "enum Opt[T] = Som(v: T) | Non",
    "m": "enum E = A | B",
}
_HIDING = "use s::* hiding E::A\n\nscope s\n  enum E = A | B\nend s\n\n"
_APPLIED_HIDING = "use s::* hiding E::A\n\nscope s\n  enum E[T] = A(x: T) | B\nend s\n\n"
_ALIASED = "use s::*\n\nscope s\n  enum E = A | B\nend s\n\ntype C = E\n"

_ACCEPTED = {
    "alias-of-a-routed-alias": ("import m2\ntype C = m2::K\nC::Green", "record base::Color::Green"),
    "alias-of-a-generic-alias": (
        "import opt\ntype K[T] = opt::Opt[T]\ntype C = K[int]\nC::Non",
        "record opt::Opt::Non",
    ),
    "alias-of-an-alias-standing-for-its-argument": (
        "import base\ntype Id[T] = T\ntype C = Id[base::Color]\ntype D = Id[Id[C]]\nD::Green",
        "record base::Color::Green",
    ),
    "sibling-through-an-alias": (f"{_HIDING}type C = E\nC::B", "record s::E::B"),
    "sibling-in-a-pattern": (
        f"{_HIDING}let v: E = E::B\ncase v of\n  | E::B => 1\n  | _ => 0",
        "int",
    ),
}

_REJECTED: dict[str, tuple[str, type[AglError], str]] = {
    "hidden-through-a-local-alias": (f"{_HIDING}type C = E\nC::A", HiddenMemberError, "C::A"),
    "hidden-through-an-imported-alias": (
        "import m\nuse m::* hiding E::A\ntype C = E\nC::A",
        HiddenMemberError,
        "C::A",
    ),
    "hidden-direct-value": (f"{_HIDING}E::A", HiddenMemberError, "E::A"),
    "hidden-direct-type": (f"{_HIDING}def f(x: E::A) -> int = 1", HiddenMemberError, "E::A"),
    "hidden-record-field": (f"{_HIDING}record R\n  x: E::A", HiddenMemberError, "E::A"),
    "hidden-alias-target": (f"{_HIDING}type K = E::A", HiddenMemberError, "E::A"),
    "hidden-applied-type": (
        f"{_APPLIED_HIDING}def f(x: E[int]::A) -> int = 1",
        HiddenMemberError,
        "E[int]::A",
    ),
    "hidden-applied-value": (f"{_APPLIED_HIDING}E[int]::A(x = 1)", HiddenMemberError, "E[int]::A"),
    "alias-of-an-alias-applied-with-too-few-arguments": (
        "import base\ntype Second[A, B] = B\ntype C = Second[int]\nC::Green",
        UnknownMemberError,
        "C::Green",
    ),
    "unknown-direct-type": (
        f"{_HIDING}def f(x: E::Zzz) -> int = 1",
        UnknownMemberError,
        "E::Zzz",
    ),
    "type-parameter-owner": (
        f"{_HIDING}def f[E](x: E::A) -> int = 1",
        UnknownQualifierError,
        "E::A",
    ),
}

_UNKNOWN_POSITIONS = {
    "value": "{q}",
    "pattern": "let v = {v}\ncase v of\n  | {q} => 1\n  | _ => 2",
    "is": "let v = {v}\nv is {q}",
    "type": "def f(x: {q}) -> int = 1",
}
_UNKNOWN_OWNERS = {
    "applied": (_APPLIED_HIDING, "E[int]::B", "E[int]::Zzz"),
    "route": ("import m\n", "m::E::A", "m::E::Zzz"),
    "alias": (_ALIASED, "C::A", "C::Zzz"),
}
_REJECTED |= {
    f"unknown-{owner}-{position}": (
        header + template.format(v=value, q=member),
        UnknownMemberError,
        member,
    )
    for owner, (header, value, member) in _UNKNOWN_OWNERS.items()
    for position, template in _UNKNOWN_POSITIONS.items()
}


@pytest.mark.parametrize(("entry", "identity"), _ACCEPTED.values(), ids=_ACCEPTED)
def test_an_alias_chain_reaches_its_target_members(
    tmp_path: Path, entry: str, identity: str
) -> None:
    verdict = inline_verdict(tmp_path, {**_LIBRARIES, "entry": entry})

    assert verdict == ("accepted", type(None), None, identity)


@pytest.mark.parametrize(("entry", "error", "span"), _REJECTED.values(), ids=_REJECTED)
def test_hiding_holds_and_an_unknown_member_stays_unknown_through_every_owner(
    tmp_path: Path, entry: str, error: type[AglError], span: str
) -> None:
    phase, cls, selected, _identity = inline_verdict(tmp_path, {**_LIBRARIES, "entry": entry})

    assert (phase, cls, span_text(entry, selected)) == ("scope", error, span)
