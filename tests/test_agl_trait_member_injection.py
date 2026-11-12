"""A bare trait member is injected wherever its trait is reached.

A trait reached at a step injects its members' names there, as an enum does its
members': an own trait, an import tail at the root or in a region, a ``use``, a
rename, or a module qualifier. An own declaration at the step claims the name
first, and a removed trait or member injects nothing. A member call with no
instance for its trait is a type error, so a rejection in the type phase proves
the member was selected.

Every probe runs inline; verdict representatives also cover file and REPL
entry boundaries through :mod:`tests.agl.qualifier_support`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.diagnostics import AglTypeError, HiddenMemberError
from agnette.agl.scope.symbols import (
    AglScopeError,
    AmbiguousQualificationError,
    UnknownMemberError,
)
from tests.agl.qualifier_support import (
    Probe,
    Scenario,
    accepted,
    assert_scenario,
    nonconstant_in_file,
    rejected,
    scenario_params,
)

_SHOW = "trait Show[A]\n  def show(x: A) -> text\n  def tag(x: A) -> text\n"
_MODULES = {
    "k": _SHOW,
    "j": "trait Pretty[A]\n  def show(x: A) -> text\n",
    "nested": "scope Kit\n  trait Show[A]\n    def show(x: A) -> text\nend Kit\n",
}


def _call(text: str = "show(1)") -> Probe:
    """A call of a trait member, which no instance backs."""
    return rejected(text, AglTypeError, text, phase="typecheck")


def _in_region(*lines: str, tail: str) -> str:
    """*lines* inside ``scope s`` followed by the statement *tail*."""
    body = "\n".join(f"  {line}" for line in "\n".join(lines).splitlines())
    return f"scope s\n{body}\nend s\n\n{tail}"


def _scenario(header: tuple[str, ...], probes: dict[str, Probe]) -> Scenario:
    return Scenario(modules=_MODULES, header=header, probes=probes)


_BARE = {"member": _call(), "other-member": _call("tag(1)")}

_INJECTING = {
    "own-trait": Scenario(
        header=(_SHOW.rstrip(),), probes={**_BARE, "qualified": _call("Show::show(1)")}
    ),
    "root-tail": _scenario(("import k::Show",), _BARE),
    "root-tail-glob": _scenario(("import k::*",), _BARE),
    "root-tail-rename": _scenario(("import k::{Show as Display}",), _BARE),
    "region-tail": _scenario(
        (),
        nonconstant_in_file(
            {
                "member": rejected(
                    _in_region("import k::Show", "let q = show(1)", tail="s::q"),
                    AglTypeError,
                    "show(1)",
                    phase="typecheck",
                )
            },
            ["member"],
        ),
    ),
    "use-glob": _scenario(("import k", "use k::*"), _BARE),
    "use-item": _scenario(("import k", "use k::Show"), _BARE),
    "use-rename": _scenario(("import k", "use k::{Show as Display}"), _BARE),
    "module-qualifier": _scenario(
        ("import k",),
        {
            "route": _call("k::show(1)"),
            "anchored-route": _call("/k::show(1)"),
            "through-trait": _call("k::Show::show(1)"),
        },
    ),
    "scoped-trait": _scenario(
        ("import nested::*",),
        {
            "bare": rejected("show(1)", AglScopeError, "show"),
            "qualified": _call("Kit::Show::show(1)"),
        },
    ),
    "scoped-trait-by-route": _scenario(
        ("import nested",),
        {"not-at-the-root": rejected("nested::show(1)", UnknownMemberError, "nested::show")},
    ),
}

_OWN_WINS = {
    "own-def": _scenario(
        ("import k::*", 'def show(x: int) -> text = "own"'),
        {"call": accepted("show(1)", "text"), "other-member": _call("tag(1)")},
    ),
    "own-def-beside-use": _scenario(
        ("import k", "use k::*", 'def show(x: int) -> text = "own"'),
        {"call": accepted("show(1)", "text")},
    ),
}

_REMOVED = {
    "hidden-trait": _scenario(
        ("import k::* hiding Show",), {"bare": rejected("show(1)", HiddenMemberError, "show")}
    ),
    "hidden-member": _scenario(
        ("import k::* hiding Show::show",),
        {
            "hidden": rejected("show(1)", HiddenMemberError, "show"),
            "hidden-qualified": rejected("Show::show(1)", HiddenMemberError, "Show::show"),
            "kept": _call("tag(1)"),
        },
    ),
    "hidden-member-use": _scenario(
        ("import k", "use k::* hiding Show::show"),
        {
            "hidden": rejected("show(1)", HiddenMemberError, "show"),
            "route-fallback": _call("k::Show::show(1)"),
            "kept": _call("tag(1)"),
        },
    ),
}

_CLASH = {
    "two-traits": _scenario(
        ("import k::*", "import j::*"),
        {
            "ambiguous": rejected("show(1)", AmbiguousQualificationError, "show"),
            "kept": _call("tag(1)"),
        },
    ),
    "one-trait-hidden": _scenario(
        ("import k::*", "import j::* hiding Pretty"), {"member": _call()}
    ),
}


class TestTraitMemberInjection:
    @pytest.mark.parametrize("scenario", scenario_params(_INJECTING))
    def test_member_is_injected_wherever_its_trait_is_reached(
        self, tmp_path: Path, scenario: Scenario
    ) -> None:
        assert_scenario(tmp_path, scenario)

    @pytest.mark.parametrize("scenario", scenario_params(_OWN_WINS))
    def test_own_declaration_claims_the_name_over_the_member(
        self, tmp_path: Path, scenario: Scenario
    ) -> None:
        assert_scenario(tmp_path, scenario)

    @pytest.mark.parametrize("scenario", scenario_params(_REMOVED))
    def test_hiding_the_trait_or_member_removes_it_by_identity(
        self, tmp_path: Path, scenario: Scenario
    ) -> None:
        assert_scenario(tmp_path, scenario)

    @pytest.mark.parametrize("scenario", scenario_params(_CLASH))
    def test_members_of_two_reached_traits_compete(
        self, tmp_path: Path, scenario: Scenario
    ) -> None:
        assert_scenario(tmp_path, scenario)
