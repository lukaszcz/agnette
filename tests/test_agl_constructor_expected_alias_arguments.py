"""A complete generic constructor call checks its fields at the expected type arguments."""

import pytest

from agnette.agl import PipelineDriver
from tests._agl_helpers import run_inline_code


@pytest.mark.parametrize("constructor", ["Box", "Choice::Some", "Wrapped"])
def test_constructor_context_preserves_aliases_in_nested_field_checks(constructor: str) -> None:
    source = f"""
type Name = text
type Ref = text
record Box[T]
  item: T
type Wrapped[T] = Box[T]
enum Choice[T]
  | Some(item: T)
  | Empty

let name: Name = "n"
let ref: Ref = "r"
let bad: {"Choice" if constructor == "Choice::Some" else constructor}[array[Name]] =
  {constructor}([ref, name])
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source)
    assert not result.ok


def test_constructor_context_preserves_aliases_in_widened_fields() -> None:
    source = """
type Name = text
type Ref = text
record Box[T]
  item: T
enum Choice[T]
  | Some(item: T)
  | Empty

let ref: Ref = "r"
let member = Choice::Some(ref)
let bad: Box[Choice[Name]] = Box(member)
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source)
    assert not result.ok


def test_constructor_context_types_lambda_parameters_at_the_written_alias(
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = """
type Name = text
instance Show[Name]
  def show(self) = "name"
record Handler[T]
  value: T
  run: T -> unit

let handler: Handler[Name] = Handler("n", fn(value) => print "%{value}")
(handler.run)(handler.value)
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source)
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "name\n"


@pytest.mark.parametrize("first", ["1", "1.5", "whole"])
def test_constructor_fields_widen_to_a_partly_known_context(
    first: str, capsys: pytest.CaptureFixture[str]
) -> None:
    source = f"""
record Pair[A, B]
  first: A
  second: B

def total[B](pair: Pair[decimal, B], extra: B) -> decimal = pair.first + 1

let whole = 1
print(total(Pair({first}, "x"), "y") > 1.5)
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source)
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "true\n"


@pytest.mark.parametrize("run", ['fn(n) => "x"', "[1]"])
def test_constructor_fields_reject_a_mismatch_with_a_partly_known_context(run: str) -> None:
    source = f"""
record Job[A, B]
  run: A
  extra: B

def start[B](job: Job[int -> int, B]) -> unit = ()

start(Job({run}, 1))
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source)
    assert not result.ok
