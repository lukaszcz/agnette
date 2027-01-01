"""Explicit evidence for dot calls and constrained trait-value members."""

from __future__ import annotations

from pathlib import Path

import pytest

from agnette.agl.scope.symbols import AglScopeError
from agnette.agl.typecheck.env import AglTypeError
from tests._agl_helpers import repl_session_with_root
from tests.agl.ir_harness import evaluate_ir_output, lower_ir, run_inline_ir
from tests.agl.module_graph import resolve_and_check_entry
from tests.agl.qualifier_support import span_text

_TRAITS = """\
trait Show[A]
  def show(x: A) -> text

trait Fmt[A]
  def fmt[B]{Show[B]}(x: A, y: B) -> text

trait Sub[A] extends Fmt[A]
  def sub(x: A) -> text

"""


def _use(receiver: str, entries: str) -> str:
    """A caller whose given ``g`` is a ``Fmt`` (``f``) or a ``Sub`` (``s``) and calls its member."""
    trait = {"f": "Fmt", "s": "Sub"}[receiver]
    return (
        _TRAITS
        + f"def use[A, B]{{{receiver}: {trait}[A], sb: Show[B]}}(x: A, y: B) -> text =\n"
        + f"  {receiver}.fmt::{{{entries}}}(x, y)\n"
    )


@pytest.mark.parametrize("receiver", ["f", "s"])
@pytest.mark.parametrize("entries", ["sb", "_"])
def test_a_member_value_call_takes_only_the_members_own_entries(
    receiver: str, entries: str
) -> None:
    resolve_and_check_entry(_use(receiver, entries))


@pytest.mark.parametrize("receiver", ["f", "s"])
def test_the_receiver_is_not_an_entry_of_the_member(receiver: str) -> None:
    with pytest.raises(AglTypeError):
        resolve_and_check_entry(_use(receiver, f"{receiver}, sb"))


@pytest.mark.parametrize("entry", ["Alias[A]", "Id[Alias[A]]"])
def test_trait_aliases_in_constraints_and_supertraits(entry: str) -> None:
    source = f"""\
trait Show[A, B]
  def show(x: A) -> B

type Result[B, A] = Show[A, B]
type Alias[A] = Result[text, A]
type Id[T] = T

trait Child[A] extends {entry}

instance Alias[int]
  def show(x) = "aliased"

instance Child[int]

def display[A]{{given: {entry}}}(x: A) -> text = given.show(x)
def display-child[A]{{Child[A]}}(x: A) -> text = display(x)

print(display-child(1))
"""
    assert evaluate_ir_output(source) == "aliased\n"


def test_a_closed_constraint_can_be_restated_with_an_alias() -> None:
    source = """\
type Closed = Eq[int]

trait Op[A]
  def same[T]{Eq[A]}(a: A, b: A, other: T) -> bool

instance op: Op[int]
  def same[Closed]{Closed}(a, b, other: Closed) = a == b

print(op.same(1, 1, "unused"))
"""
    assert evaluate_ir_output(source) == "true\n"


@pytest.mark.parametrize(
    "entry", ["Plain", "Wrapped[A]", "Second[A]", "Second[A, array[A]]", "Second[A, A]"]
)
def test_non_trait_aliases_are_rejected_in_constraints(entry: str) -> None:
    source = f"""\
type Plain = int
type Wrapped[T] = array[T]
type Second[X, Y] = Y

def f[A]{{{entry}}}(x: A) -> A = x
"""
    with pytest.raises(AglScopeError):
        resolve_and_check_entry(source)


def test_dot_call_type_arguments_contextualize_explicit_evidence() -> None:
    source = """\
trait Label[A]
  def label(x: A) -> int

record Runner
  offset: int

def Runner::run[T]{Label[T]}(self, x: T) -> int = self.offset + label(x)

let r = Runner(offset = 10)
print(r.run::[int]::{Label(label = fn(x) => x + 1)}(2))
"""
    assert evaluate_ir_output(source) == "13\n"


def test_recursive_dot_call_defers_explicit_evidence_until_receiver_is_known() -> None:
    source = """\
trait Step[A]
  def step(self) -> int

instance Step[int]
  def step(self) = self + 1

def count(n: int) =
  if n == 0 => 0 else => count(n - 1).step::{_}()

print(count(3))
"""
    assert evaluate_ir_output(source) == "3\n"


_RUN = """\
trait Input[A]
  def read(x: A) -> int

trait Run[A]
  def run{Input[A]}(x: A) -> int

def passthrough[A]{given: Input[A]}() -> Input[A] = given
def read-with[A]{Input[A]}(x: A) -> int = read(x)
def fallback() -> Run[int] = Run(run = fn(x) => 40)
def by-value() -> Input[int] = Input(read = fn(x: int) => x)

"""


@pytest.mark.parametrize(
    "result, constructor",
    [
        (" -> Run[int]", "Run(run = fn(x) => read(x))"),
        (" -> Run[int]", "Run::[int](run = fn(x) => read(x))"),
        ("", "Run(run = fn(x: int) => read(x))"),
        ("", "Run(run = fn(x: int) => read::[int](x))"),
    ],
)
def test_trait_constructor_member_uses_callers_evidence(result: str, constructor: str) -> None:
    source = (
        _RUN
        + f"""\
instance def visible: Input[int] = Input(read = fn(x) => 40)
def build(){result} = {constructor}

print(build().run::{{by-value()}}(3))
"""
    )
    assert evaluate_ir_output(source) == "3\n"


def test_a_trait_constructor_applied_to_types_is_a_function_value() -> None:
    source = """\
trait Label[A]
  def size(self) -> int
  def label(self) -> text = "a %{self}"

let build = Label::[int]
let label = build(fn(x) => x, fn(x) => "b")
print(label.label(1))
"""
    assert evaluate_ir_output(source) == "b\n"


def test_a_member_constructor_is_no_reference_for_a_generic_member() -> None:
    source = """\
enum Cell[T]
  | Full(value: T)

trait Make[A]
  def make[T](x: T) -> Cell[T]

def maker() -> Make[int] = Make(make = Cell::Full)
"""
    with pytest.raises(AglTypeError) as raised:
        resolve_and_check_entry(source)

    assert span_text(source, raised.value.span) == "Cell::Full"


_SELF_REFERENCE = """\
trait Reader[A, B]
  def read-input(x: A) -> int

instance reader[A]{Run[A], i: Input[A]}: Reader[A, int]
  def read-input(x) = i.read(x)

def read-via[A]{r: Reader[A, int]}(x: A) -> int = r.read-input(x)

"""


@pytest.mark.parametrize("evidence", ["::{reader::{recursive, _}}", ""])
def test_deferred_member_evidence_can_reference_its_own_instance(evidence: str) -> None:
    source = (
        _RUN
        + _SELF_REFERENCE
        + f"""\
instance def recursive: Run[int] = Run::[int](run = read-via{evidence})

print(recursive.run::{{by-value()}}(3))
"""
    )
    assert evaluate_ir_output(source) == "3\n"


def test_eager_member_evidence_cannot_reference_its_own_instance() -> None:
    source = (
        _RUN
        + _SELF_REFERENCE
        + """\
instance def input: Input[int] = Input(read = fn(x: int) => x)
instance def recursive: Run[int] = Run::[int](run = read-via::{reader::{recursive, input}})
"""
    )
    with pytest.raises(AglTypeError, match="defined in terms of itself"):
        resolve_and_check_entry(source)


def test_eager_member_evidence_after_a_lambda_cannot_reference_its_own_instance() -> None:
    source = """\
trait Pair[A]
  def first(x: A) -> int
  def second(x: A) -> int

def use-first[A]{Pair[A]}(x: A) -> int = first(x)

instance def recursive: Pair[int] = Pair(
  first = fn(x: int) => 1,
  second = use-first::{recursive},
)
"""
    with pytest.raises(AglTypeError, match="defined in terms of itself"):
        resolve_and_check_entry(source)


_BUILD_DEFERRED = """\
def build(skip: bool) -> Run[int] =
  Run::[int](run = read-with::{if skip => return fallback() else => passthrough::[int]()})
"""


def test_deferred_evidence_cannot_return_from_the_constructor_caller() -> None:
    source = _RUN + _BUILD_DEFERRED + "\nprint(build(true).run::{by-value()}(3) + 2)\n"
    result, output = run_inline_ir(source)
    assert not result.ok and result.error is None
    assert result.diagnostics and not output


def test_repl_rejects_return_from_deferred_evidence(tmp_path: Path) -> None:
    session = repl_session_with_root(tmp_path)
    assert session.eval_entry(_RUN).ok
    failed = session.eval_entry(_BUILD_DEFERRED)
    assert isinstance(failed.failure, AglTypeError)
    assert session.eval_entry("def build() -> Run[int] = fallback()").ok


@pytest.mark.parametrize("exit_keyword", ["break", "continue"])
def test_deferred_evidence_cannot_exit_an_enclosing_loop(exit_keyword: str) -> None:
    source = (
        _RUN
        + f"""\
def build(skip: bool) -> Run[int] =
  for n in [1] do
    let r = Run::[int](run = read-with::{{if skip => {exit_keyword} else => passthrough::[int]()}})
  fallback()
"""
    )
    with pytest.raises(AglTypeError):
        lower_ir(source)


def test_eager_evidence_can_return_from_the_constructor_caller() -> None:
    source = (
        _RUN
        + """\
def build(skip: bool) -> Run[int] =
  Run(run = read-with::{if skip => return fallback() else => by-value()})

print(build(true).run::{by-value()}(3) + 2)
print(build(false).run::{by-value()}(3) + 2)
"""
    )
    assert evaluate_ir_output(source) == "42\n5\n"


def test_deferred_evidence_keeps_local_loop_and_lambda_exits() -> None:
    source = (
        _RUN
        + """\
def build() -> Run[int] =
  Run::[int](run = read-with::{(
    for n in [1, 2] do if n == 1 => continue; break done;
    let evidence = passthrough::[int]();
    Input(read = fn(x: int) => (return evidence.read(x)))
  )})

print(build().run::{by-value()}(3) + 2)
"""
    )
    assert evaluate_ir_output(source) == "5\n"
