"""Tests for the builtin-trait vocabulary in `agnette.agl.builtin_traits`."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from agnette.agl.builtin_traits import (
    BuiltinTrait,
    close_constraints,
    strongest_constraint,
)
from agnette.agl.parser.parser import parse_program
from agnette.agl.typecheck.env import AglTypeError
from tests.agl.module_graph import resolve_and_check_inline_program_ast


@pytest.mark.parametrize("trait", list(BuiltinTrait))
def test_builtin_trait_is_spelled_by_its_name(trait: BuiltinTrait) -> None:
    assert BuiltinTrait.named(trait.value) is trait


@pytest.mark.parametrize("name", ["Show", "eq", ""])
def test_unknown_name_is_no_builtin_trait(name: str) -> None:
    assert BuiltinTrait.named(name) is None


def test_close_constraints_hashable_implies_eq() -> None:
    assert close_constraints(frozenset({BuiltinTrait.HASHABLE})) == frozenset(
        {BuiltinTrait.HASHABLE, BuiltinTrait.EQ}
    )


def test_close_constraints_eq_alone_stays_eq() -> None:
    assert close_constraints(frozenset({BuiltinTrait.EQ})) == frozenset({BuiltinTrait.EQ})


def test_close_constraints_empty_stays_empty() -> None:
    assert close_constraints(frozenset()) == frozenset()


_UNBOUNDED_MERGE_PROGRAM = """\
def f[K, V](a: dict[K, V], b: dict[K, V]) -> int = a.merge(b).size()

program def main() -> unit =
  print(f({1: 1}, {2: 2}))
"""

_DIAGNOSTICS_SCRIPT = """\
import sys
from agnette.agl import PipelineDriver

result = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).run(sys.argv[1])
print(" | ".join(d.message for d in result.diagnostics))
"""


@pytest.mark.parametrize("hash_seed", ["0", "2"])
def test_unmet_bound_reports_strongest_kind_under_any_hash_seed(hash_seed: str) -> None:
    """Seeds 0 and 2 give the two frozenset orders; the strongest unmet kind is named in both."""
    done = subprocess.run(
        [sys.executable, "-c", _DIAGNOSTICS_SCRIPT, _UNBOUNDED_MERGE_PROGRAM],
        env={**os.environ, "PYTHONHASHSEED": hash_seed},
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Hashable" in done.stdout


def test_strongest_constraint_prefers_hashable_over_eq() -> None:
    both = close_constraints(frozenset({BuiltinTrait.HASHABLE}))
    assert strongest_constraint(both) is BuiltinTrait.HASHABLE
    assert strongest_constraint(frozenset({BuiltinTrait.EQ})) is BuiltinTrait.EQ


_LOCAL_EQ = "scope Kit\n  builtin trait Eq[A]\nend Kit\n"
_USER_EQ = "scope Kit\n  trait Eq[A]\nend Kit\n"


def _check(source: str) -> None:
    resolve_and_check_inline_program_ast(parse_program(source))


class TestBuiltinTraitShape:
    """A ``builtin trait`` extends what its host contract says, however it is spelled."""

    def test_extends_entry_is_compared_resolved_not_spelled(self) -> None:
        _check("use Kit::Eq as E\n" + _LOCAL_EQ + "builtin trait Hashable[A] extends E[A]\n()\n")

    def test_extends_entry_naming_a_user_trait_called_eq_is_rejected(self) -> None:
        with pytest.raises(AglTypeError):
            _check(_USER_EQ + "builtin trait Hashable[A] extends Kit::Eq[A]\n()\n")

    def test_missing_supertrait_is_rejected(self) -> None:
        with pytest.raises(AglTypeError):
            _check("builtin trait Hashable[A]\n()\n")

    def test_builtin_trait_named_like_no_host_trait_is_rejected(self) -> None:
        with pytest.raises(AglTypeError):
            _check("builtin trait Mystery[A]\n()\n")

    def test_identity_is_the_name_wherever_declared(self) -> None:
        _check(_LOCAL_EQ + "def same[T]{Kit::Eq[T]}(a: T, b: T) -> bool = a == b\n()\n")
