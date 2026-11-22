"""Tests for `{Hashable[K], Eq[T]}` constraint-block syntax, AST, and scope.

Covers grammar/transformer parsing of a constraint block on every generic
function declaration form (free `def`, `extern def`, `builtin def`, and
builtin/nominal receiver methods), the AST shape it builds, and the scope-level
well-formedness checks: an entry must be an unnamed `Eq[P]`/`Hashable[P]`
resolved by scope (unknown traits, named entries, and non-parameter arguments
are rejected), a
constrained name must be an in-scope type parameter (the declaration's own or
its receiver's), no duplicate entry on one parameter, and no block on a
declaration with no type parameters. A block is
grammatically illegal on `record`/`enum`/`exception`/`type`.

No typing effect is exercised here: constraints are carried on the AST and
validated for well-formedness only.
"""

from __future__ import annotations

import os

import pytest

from agnette.agl import PipelineDriver, artifact_serialization
from agnette.agl.diagnostics import AglTypeError
from agnette.agl.parser import AglSyntaxError
from agnette.agl.parser.parser import parse_program
from agnette.agl.scope import ModuleResolution
from agnette.agl.scope.symbols import AglScopeError, TypeArgumentsError
from agnette.agl.syntax.nodes import Constraint, FuncDef
from agnette.agl.syntax.types import AppliedT, NameT
from agnette.agl.syntax.visitor import walk
from tests.agl.module_graph import resolve_and_check_entry, resolve_inline_entry


def first(source: str) -> FuncDef:
    """Parse *source* and return its first top-level item, asserted a FuncDef."""
    item = parse_program(source.strip()).body.items[0]
    assert isinstance(item, FuncDef)
    return item


def constraint_entry(constraint: Constraint) -> tuple[str, str]:
    """Return *constraint* as ``(trait name, argument name)`` for a ``Trait[arg]`` entry."""
    trait = constraint.trait
    assert isinstance(trait, AppliedT)
    (arg,) = trait.args
    assert isinstance(arg, NameT)
    return trait.name, arg.name


def entries(fd: FuncDef) -> list[tuple[str, str]]:
    """Return *fd*'s unnamed ``Trait[arg]`` constraint entries."""
    assert all(c.name is None for c in fd.constraints)
    return [constraint_entry(c) for c in fd.constraints]


def nth(source: str, index: int) -> FuncDef:
    """Parse *source* and return its *index*-th top-level item, asserted a FuncDef."""
    item = parse_program(source.strip()).body.items[index]
    assert isinstance(item, FuncDef)
    return item


def parse_and_resolve(source: str) -> ModuleResolution:
    """Resolve test-only inline source as ``agm exec -c`` does."""
    return resolve_inline_entry(source)


def reject_unknown_type(source: str) -> AglTypeError:
    """Assert that *source* names an unknown type and return the error."""
    with pytest.raises(AglTypeError) as exc_info:
        parse_and_resolve(source)
    return exc_info.value


def reject_scope(source: str) -> AglScopeError:
    """Assert that *source* fails scope resolution and return the error."""
    with pytest.raises(AglScopeError) as exc_info:
        parse_and_resolve(source)
    return exc_info.value


# ---------------------------------------------------------------------------
# Grammar / transformer: parsing across every declaration head form
# ---------------------------------------------------------------------------


class TestConstraintBlockParsing:
    def test_free_def_single_constraint(self) -> None:
        fd = first("def f[K, V]{Hashable[K]}(d: K, v: V) -> K = d")
        assert entries(fd) == [("Hashable", "K")]

    def test_free_def_multiple_constraints_preserve_order(self) -> None:
        fd = first("def f[K, V]{Hashable[K], Eq[V]}(d: K, v: V) -> K = d")
        assert entries(fd) == [
            ("Hashable", "K"),
            ("Eq", "V"),
        ]

    def test_constraint_block_allows_trailing_comma(self) -> None:
        fd = first("def f[K]{Hashable[K],}(x: K) -> unit = ()")
        assert entries(fd) == [("Hashable", "K")]

    def test_no_constraint_block_is_empty(self) -> None:
        fd = first("def f[K](x: K) -> K = x")
        assert fd.constraints == ()

    def test_spaced_brace_form_parses(self) -> None:
        fd = first("def f[K] {Hashable[K]}(x: K) -> K = x")
        assert entries(fd) == [("Hashable", "K")]

    def test_multiline_block_parses(self) -> None:
        fd = first("def f[K, V]{\n  Hashable[K],\n  Eq[V],\n}(k: K, v: V) -> K = k")
        assert entries(fd) == [
            ("Hashable", "K"),
            ("Eq", "V"),
        ]

    def test_extern_def_constraint_block(self) -> None:
        fd = first("extern def f[K]{Hashable[K]}(x: K) -> unit")
        assert fd.is_extern is True
        assert entries(fd) == [("Hashable", "K")]

    def test_builtin_def_constraint_block(self) -> None:
        fd = first("builtin def f[K]{Eq[K]}(x: K) -> unit")
        assert fd.is_builtin is True
        assert entries(fd) == [("Eq", "K")]

    def test_program_def_constraint_block(self) -> None:
        fd = first("program def f[K]{Eq[K]}(x: K) -> unit = ()")
        assert fd.is_program is True
        assert entries(fd) == [("Eq", "K")]

    def test_builtin_receiver_method_constrains_receiver_param(self) -> None:
        fd = first("def array[E]::probe{Eq[E]}(self) -> bool = true")
        assert fd.type_param_slots == ("E",)
        assert entries(fd) == [("Eq", "E")]

    def test_builtin_receiver_method_constrains_receiver_and_own_params(self) -> None:
        fd = first(
            "def array[E]::regroup[U]{Eq[E], Hashable[U]}(self, f: E -> U) -> array[U] = self"
        )
        assert fd.type_param_slots == ("E", "U")
        assert entries(fd) == [
            ("Eq", "E"),
            ("Hashable", "U"),
        ]

    def test_nominal_receiver_method_constrains_receiver_param(self) -> None:
        source = "record Box[T]\n  value: T\ndef Box::get[E]{Eq[E]}(self) -> E = self.value\n"
        fd = nth(source, 1)
        assert fd.type_param_slots == ("E",)
        assert entries(fd) == [("Eq", "E")]

    def test_nominal_receiver_method_constrains_receiver_and_own_params(self) -> None:
        source = (
            "record Box[T]\n"
            "  value: T\n"
            "def Box::m[E, U]{Eq[E], Hashable[U]}(self, other: U) -> bool = true\n"
        )
        fd = nth(source, 1)
        assert fd.type_param_slots == ("E", "U")
        assert entries(fd) == [
            ("Eq", "E"),
            ("Hashable", "U"),
        ]

    @pytest.mark.parametrize(
        "source", ["def f[K]{ Eq K}(x: K) -> K = x", "def f[K]{ Hashable K}(x: K) -> K = x"]
    )
    def test_old_juxtaposition_form_rejected(self, source: str) -> None:
        with pytest.raises(AglSyntaxError):
            parse_program(source)

    @pytest.mark.parametrize("entry", ["text", "int", "array[int]", "(K) -> K", "K -> K"])
    def test_non_named_entry_rejected(self, entry: str) -> None:
        with pytest.raises(AglSyntaxError):
            parse_program(f"def f[K]{{{entry}}}(x: K) -> K = x")

    def test_named_entry_parses(self) -> None:
        fd = first("def f[K]{eq-k: Eq[K]}(x: K) -> K = x")
        (constraint,) = fd.constraints
        assert constraint.name == "eq-k"
        assert constraint_entry(constraint) == ("Eq", "K")

    def test_bare_and_qualified_entries_parse(self) -> None:
        fd = first("def f[K]{Show, std::Show[K]}(x: K) -> K = x")
        bare, qualified = fd.constraints
        assert isinstance(bare.trait, NameT)
        assert isinstance(qualified.trait, AppliedT)
        assert qualified.trait.qualifier is not None

    @pytest.mark.parametrize(
        "source",
        [
            "record Box[T]{Eq[T]}\n  value: T\n",
            "enum Outcome[T]{Eq[T]}\n  | Ok(value: T)\n",
            "exception Failure[T]{Eq[T]}\n  value: T\n",
            "type Pair[T]{Eq[T]} = array[T]\n",
        ],
    )
    def test_constraint_block_illegal_on_type_declarations(self, source: str) -> None:
        with pytest.raises(AglSyntaxError):
            parse_program(source)


# ---------------------------------------------------------------------------
# AST node: Constraint
# ---------------------------------------------------------------------------


class TestConstraintNode:
    def test_walk_visits_func_def_constraints(self) -> None:
        fd = first("def f[K, V]{Hashable[K], Eq[V]}(d: K, v: V) -> K = d")
        visited: list[object] = []
        walk(fd, visited.append)
        seen = [constraint_entry(n) for n in visited if isinstance(n, Constraint)]
        assert seen == [("Hashable", "K"), ("Eq", "V")]

    def test_walk_visits_the_trait_of_each_entry(self) -> None:
        fd = first("def f[K]{value::Hashable[K]}(d: K) -> K = d")
        visited: list[object] = []
        walk(fd, visited.append)
        applied = [n for n in visited if isinstance(n, AppliedT) and n.name == "Hashable"]
        assert len(applied) == 1
        assert any(isinstance(n, NameT) and n.name == "K" for n in visited)

    def test_func_def_with_constraints_round_trips_through_artifact_serialization(self) -> None:
        """A cached compiler artifact must be able to restore a constrained FuncDef."""
        fd = first("def f[K, V]{Hashable[K], Eq[V]}(d: K, v: V) -> K = d")
        key = os.urandom(16)
        artifact_serialization.save(key, "test-constraint-round-trip", fd)
        restored = artifact_serialization.load(key, "test-constraint-round-trip")
        assert restored == fd


# ---------------------------------------------------------------------------
# Scope: constraint-block well-formedness
# ---------------------------------------------------------------------------


class TestConstraintScopeValidation:
    def test_valid_single_constraint_accepted(self) -> None:
        parse_and_resolve("def f[K]{Hashable[K]}(x: K) -> K = x\n()\n")

    def test_valid_multiple_constraints_on_distinct_params_accepted(self) -> None:
        parse_and_resolve("def f[K, V]{Hashable[K], Eq[V]}(k: K, v: V) -> K = k\n()\n")

    def test_same_kind_on_distinct_params_accepted(self) -> None:
        parse_and_resolve("def f[K, V]{Eq[K], Eq[V]}(k: K, v: V) -> K = k\n()\n")

    def test_compound_argument_accepted(self) -> None:
        parse_and_resolve("def f[K]{Eq[array[K]]}(x: array[K]) -> bool = x == x\n()\n")

    def test_user_trait_entry_accepted_named_or_not(self) -> None:
        source = "trait Show[A]\n  def show(x: A) -> text\n"
        parse_and_resolve(source + "def f[K]{Show[K]}(x: K) -> text = show(x)\n()\n")
        parse_and_resolve(source + "def f[K]{s: Show[K]}(x: K) -> text = show(x)\n()\n")

    def test_named_entry_clashing_with_a_parameter_rejected(self) -> None:
        source = "trait Show[A]\n  def show(x: A) -> text\n"
        with pytest.raises(AglScopeError):
            parse_and_resolve(source + "def f[K]{x: Show[K]}(x: K) -> K = x\n()\n")

    def test_builtin_receiver_method_constraint_accepted(self) -> None:
        parse_and_resolve("def array[E]::probe{Eq[E]}(self) -> bool = true\n()\n")

    def test_nominal_receiver_method_constraint_accepted(self) -> None:
        parse_and_resolve(
            "record Box[T]\n  value: T\ndef Box::get[E]{Eq[E]}(self) -> E = self.value\n()\n"
        )

    def test_constrained_name_not_a_type_parameter_rejected(self) -> None:
        err = reject_unknown_type("def f[K]{Hashable[V]}(x: K) -> K = x\n()\n")
        span = err.span
        assert span is not None
        # "V" -- the unknown type the constraint mentions.
        assert (span.start_line, span.start_col, span.end_line, span.end_col) == (1, 19, 1, 20)

    def test_duplicate_constraint_rejected(self) -> None:
        err = reject_scope("def f[K]{Eq[K], Eq[K]}(x: K) -> K = x\n()\n")
        span = err.span
        assert span is not None
        # The second, repeated "Eq[K]" clause.
        assert (span.start_line, span.start_col, span.end_line, span.end_col) == (1, 17, 1, 22)

    @pytest.mark.parametrize(
        ("block", "column"), [("Eq[K], Hashable[K]", 10), ("Hashable[K], Eq[K]", 23)]
    )
    def test_entailed_entry_rejected_at_the_entailed_entry(self, block: str, column: int) -> None:
        """A supertrait of another entry adds nothing; typing rejects it, naming that entry."""
        with pytest.raises(AglTypeError, match="redundant") as exc_info:
            resolve_and_check_entry(f"def f[K]{{{block}}}(x: K) -> K = x")
        span = exc_info.value.span
        assert span is not None
        assert (span.start_line, span.start_col) == (1, column)

    def test_block_on_declaration_without_type_parameters_rejected(self) -> None:
        err = reject_scope("def f{Eq[int]}(x: int) -> int = x\n()\n")
        span = err.span
        assert span is not None
        # The first constraint's span, not the whole declaration.
        assert (span.start_line, span.start_col, span.end_line, span.end_col) == (1, 7, 1, 14)

    def test_method_constrained_name_neither_receiver_nor_own_param_rejected(self) -> None:
        """`Z` names neither the receiver's `E` nor a fresh own type parameter: it is unknown."""
        err = reject_unknown_type("def array[E]::m[U]{Eq[Z]}(self, other: U) -> bool = true\n()\n")
        span = err.span
        assert span is not None
        assert (span.start_line, span.start_col, span.end_line, span.end_col) == (1, 23, 1, 24)

    def test_invalid_receiver_is_rejected_at_its_head_not_its_constraint(self) -> None:
        """An explicit-type-argument receiver on a nominal record is rejected at the receiver.

        Constraint validation must not preempt it with a "not a type
        parameter" error once the receiver's own applied argument covers the
        constrained name.
        """
        err = reject_scope(
            "record Box[T]\n  value: T\ndef Box[T]::get{Eq[T]}(self) -> T = self.value\n()\n"
        )
        assert isinstance(err, TypeArgumentsError)
        span = err.span
        assert span is not None
        assert (span.start_line, span.start_col, span.end_col) == (3, 5, 11)

    def test_invalid_receiver_reports_receiver_error_not_constraint_error(self) -> None:
        """End to end, the pipeline reports the receiver error, not a constraint one.

        The location pins it to "Box[T]" (the receiver), not "Eq[T]" (the
        constraint clause, which would be reported at a later column).
        """
        source = (
            "record Box[T]\n"
            "  value: T\n"
            "def Box[T]::get{Eq[T]}(self) -> T = self.value\n"
            "program def main() -> unit = ()\n"
        )
        prepared = PipelineDriver.prepare_program(source, default_stdlib=False)
        discovery = PipelineDriver(
            get_sandbox_context=None, resolve_agent_spec=None
        ).discover_programs(prepared)
        assert discovery.checked is None
        (diagnostic,) = discovery.diagnostics
        assert (diagnostic.line, diagnostic.column, diagnostic.end_column) == (3, 5, 11)


class TestResolvedTraitApplications:
    @pytest.mark.parametrize(
        "declaration",
        [
            "def f[A]{{Tag[array[A]], {second}}}(x: A) -> A = x",
            "trait Child[A] extends Tag[array[A]], {second}",
        ],
    )
    def test_alias_equivalent_entry_is_rejected(self, declaration: str) -> None:
        prefix = "trait Tag[A]\ntype Wrapped[A] = array[A]\n"
        duplicate = "Tag[Wrapped[A]]"
        line = declaration.format(second=duplicate)
        with pytest.raises(AglTypeError) as exc_info:
            resolve_and_check_entry(prefix + line, default_stdlib=False)
        span = exc_info.value.span
        assert span is not None
        assert (span.start_line, span.start_col) == (3, line.index(duplicate) + 1)

        distinct = declaration.format(second="Tag[Wrapped[array[A]]]")
        resolve_and_check_entry(prefix + distinct, default_stdlib=False)


class TestConstraintEntryRejections:
    """A malformed constraint entry is a static error."""

    @pytest.mark.parametrize(
        "source",
        [
            "def f[K]{k: Eq[K]}(x: K) -> K = x\n()\n",
            "def f[K]{Eq}(x: K) -> K = x\n()\n",
            "def f[K]{Eq[K, K]}(x: K) -> K = x\n()\n",
            "def f[K]{Eq[int]}(x: K) -> K = x\n()\n",
            "extern def f[K]{Decodable[K]}(x: K) -> K\n()\n",
        ],
    )
    def test_unsupported_entry_rejected(self, source: str) -> None:
        err = reject_scope(source)
        span = err.span
        assert span is not None
        assert span.start_line == 1

    def test_unknown_trait_rejected(self) -> None:
        err = reject_unknown_type("def f[K]{Show[K]}(x: K) -> K = x\n()\n")
        span = err.span
        assert span is not None
        assert span.start_line == 1


class TestConstraintEntriesResolveByScope:
    """A constraint entry names whatever trait its spelling selects."""

    @pytest.mark.parametrize("name", ["Eq", "Hashable"])
    def test_user_record_shadowing_builtin_trait_is_not_a_trait(self, name: str) -> None:
        err = reject_scope(
            f"record {name}\n  value: int\ndef f[K]{{{name}[K]}}(x: K) -> K = x\n()\n"
        )
        span = err.span
        assert span is not None
        # The entry `Eq[K]` itself, not the record declaration.
        assert (span.start_line, span.start_col, span.end_col) == (3, 10, 13 + len(name))
