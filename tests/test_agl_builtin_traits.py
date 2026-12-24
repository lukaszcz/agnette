"""Tests for the builtin-trait vocabulary in `agnette.agl.builtin_traits`."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from agnette.agl.builtin_traits import BuiltinTrait
from agnette.agl.diagnostics import AglError
from agnette.agl.parser.parser import parse_program
from agnette.agl.scope.symbols import AglScopeError
from agnette.agl.typecheck.env import AglTypeError
from tests.agl.module_graph import resolve_and_check_inline_program_ast


@pytest.mark.parametrize("trait", list(BuiltinTrait))
def test_builtin_trait_is_spelled_by_its_name(trait: BuiltinTrait) -> None:
    assert BuiltinTrait.named(trait.value) is trait


@pytest.mark.parametrize("name", ["show", "eq", ""])
def test_unknown_name_is_no_builtin_trait(name: str) -> None:
    assert BuiltinTrait.named(name) is None


_UNBOUNDED_MERGE_PROGRAM = """\
def f[K, V](a: dict[K, V], b: dict[K, V]) -> int = a.merge(b).size()

program def main() -> unit =
  print(f({1: 1}, {2: 2}))
"""

_DIAGNOSTICS_SCRIPT = """\
import sys
from agnette.agl import PipelineDriver

result = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None).run(sys.argv[1])
print(" | ".join(f"{d.line}:{d.column} {d.message}" for d in result.diagnostics))
"""


def _diagnostics_under_hash_seed(hash_seed: str) -> str:
    done = subprocess.run(
        [sys.executable, "-c", _DIAGNOSTICS_SCRIPT, _UNBOUNDED_MERGE_PROGRAM],
        env={**os.environ, "PYTHONHASHSEED": hash_seed},
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


def test_unmet_bound_is_reported_identically_under_any_hash_seed() -> None:
    """Seeds 0 and 2 give the two frozenset orders of the unmet builtin bounds."""
    reported = _diagnostics_under_hash_seed("0")
    assert reported.strip()
    assert _diagnostics_under_hash_seed("2") == reported


_LOCAL_EQ = "scope Kit\n  builtin trait Eq[A]\nend Kit\n"
_USER_EQ = "scope Kit\n  trait Eq[A]\nend Kit\n"


def _check(source: str) -> None:
    resolve_and_check_inline_program_ast(parse_program(source))


def _rejected(error: type[AglError], source: str) -> tuple[int, str]:
    """Check *source*, expecting *error*; return its line and the source text it spans."""
    with pytest.raises(error) as raised:
        _check(source)
    span = raised.value.span
    assert span is not None
    return span.start_line, source[span.start_offset : span.end_offset]


class TestBuiltinTraitShape:
    """A ``builtin trait`` extends what its host contract says, however it is spelled."""

    def test_extends_entry_is_compared_resolved_not_spelled(self) -> None:
        _check("use Kit::Eq as E\n" + _LOCAL_EQ + "builtin trait Hashable[A] extends E[A]\n()\n")

    def test_extends_entry_through_an_alias(self) -> None:
        _check(_LOCAL_EQ + "type E[T] = Kit::Eq[T]\nbuiltin trait Hashable[A] extends E[A]\n()\n")

    def test_duplicate_extends_entries_through_an_alias_are_rejected(self) -> None:
        source = (
            _LOCAL_EQ + "type E[T] = Kit::Eq[T]\n"
            "builtin trait Hashable[A] extends E[A], Kit::Eq[A]\n()\n"
        )
        assert _rejected(AglTypeError, source) == (5, "Kit::Eq[A]")

    def test_extends_entry_naming_a_user_trait_called_eq_is_rejected(self) -> None:
        source = _USER_EQ + "builtin trait Hashable[A] extends Kit::Eq[A]\n()\n"
        assert _rejected(AglTypeError, source) == (
            4,
            "builtin trait Hashable[A] extends Kit::Eq[A]",
        )

    def test_missing_supertrait_is_rejected(self) -> None:
        source = "builtin trait Hashable[A]\n()\n"
        assert _rejected(AglTypeError, source) == (1, "builtin trait Hashable[A]")

    def test_extra_type_parameter_is_rejected(self) -> None:
        source = "builtin trait Eq[A, B]\n()\n"
        assert _rejected(AglTypeError, source) == (1, "builtin trait Eq[A, B]")

    def test_extra_supertrait_is_rejected(self) -> None:
        source = "builtin trait Eq[A]\nbuiltin trait Decodable[A] extends Eq[A]\n()\n"
        assert _rejected(AglTypeError, source) == (2, "builtin trait Decodable[A] extends Eq[A]")

    def test_builtin_trait_named_like_no_host_trait_is_rejected(self) -> None:
        source = "builtin trait Mystery[A]\n()\n"
        assert _rejected(AglTypeError, source) == (1, "builtin trait Mystery[A]")

    def test_identity_is_the_name_wherever_declared(self) -> None:
        _check(_LOCAL_EQ + "def same[T]{Kit::Eq[T]}(a: T, b: T) -> bool = a == b\n()\n")


def test_non_evidence_builtin_constraint_through_an_alias() -> None:
    source = _LOCAL_EQ + "type E[A] = Kit::Eq[A]\n"
    _check(source + "def same[T]{E[T]}(a: T, b: T) -> bool = a == b\n()\n")
    named = source + "def same[T]{given: E[T]}(a: T, b: T) -> bool = a == b\n()\n"
    assert _rejected(AglScopeError, named) == (5, "given: E[T]")


_IMPLIED = (
    "builtin trait Show[A]\n  def show(self) -> text\n"
    "builtin trait Complete[A]\n  def completions(prefix: text) -> array[text]\n"
    "trait Named[A]\n"
    "record Box[T]\n  x: T\n"
)


def _complete_box(context: str) -> str:
    return f"instance[T]{{{context}}} Complete[Box[T]]\n  def completions(prefix) = [prefix]\n()\n"


@pytest.mark.parametrize("context", ["Show[T]", "Complete[T]"])
def test_the_context_of_complete_may_name_the_traits_every_type_has(context: str) -> None:
    _check(_IMPLIED + _complete_box(context))


def test_the_context_of_complete_may_not_name_another_trait() -> None:
    source = _IMPLIED + _complete_box("Named[T]")
    assert _rejected(AglTypeError, source) == (8, "Named[T]")
