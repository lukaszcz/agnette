"""Widening maps the arguments of a generic result through the enum's members."""

import pytest

from agnette.agl import PipelineDriver
from tests._agl_helpers import run_inline_code


@pytest.mark.parametrize("value", ["member", "subset"])
def test_enum_widening_joins_the_corresponding_parameters(
    value: str, capsys: pytest.CaptureFixture[str]
) -> None:
    source = f"""
type Name = text
type Ref = text
instance Show[Name]
  def show(self) = "name"
instance Show[Ref]
  def show(self) = "ref"

record Pair[A, B]
  first: A
  second: B
enum Wide[A, B]
  | ::Pair[B, A]
  | Neither
enum Narrow[A, B]
  | ::Pair[A, B]

def keep[T](item: T) -> T = item
def pick[T](first: T, second: T) -> T = second
def widen[A, B](value: Wide[A, B]) -> Wide[A, B] = value
def show-pair[A, B](value: Wide[A, B]) -> unit =
  case value of
    | Pair(first = _ as first, second = _ as second) => print "%{{first}}:%{{second}}"
    | Neither => ()

let name: Name = "n"
let ref: Ref = "r"
let member = Pair(ref, name)
let subset: Narrow[Ref, Name] = member
let wider: Wide[Name, Ref] = member
show-pair(pick(keep(wider), keep({value})))
show-pair(widen(keep({value})))
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source)
    assert result.ok, result.diagnostics
    assert capsys.readouterr().out == "ref:name\nref:name\n"


def test_enum_widening_checks_a_referenced_members_fixed_alias() -> None:
    source = """
type Name = text
type Ref = text
record Cell[A]
  item: A
enum Choice[A]
  | ::Cell[Name]
  | Other(value: A)

def keep[T](item: T) -> T = item
def pick[T](first: T, second: T) -> T = second

let ref: Ref = "r"
let choice: Choice[Ref] = Other(ref)
let bad = pick(choice, keep(Cell(ref)))
"""
    runtime = PipelineDriver(resolve_agent_spec=None, get_sandbox_context=None)
    result = run_inline_code(runtime, source)
    assert not result.ok
