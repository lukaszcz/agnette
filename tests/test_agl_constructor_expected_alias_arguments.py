"""A complete generic constructor call checks its fields at the expected type arguments."""

import pytest

from agnette.agl import PipelineDriver
from agnette.agl.diagnostics import AglTypeError
from agnette.agl.syntax.nodes import Call, LetDecl
from tests._agl_helpers import run_inline_code
from tests.agl.module_graph import resolve_and_check_inline_entry
from tests.agl.qualifier_support import span_text

_ALIASES = """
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
"""


@pytest.mark.parametrize(
    ("expected", "constructor"),
    [("Box", "Box"), ("Choice", "Choice::Some"), ("Wrapped", "Wrapped")],
)
def test_constructor_context_preserves_aliases_in_nested_field_checks(
    expected: str, constructor: str
) -> None:
    accepted = f"{_ALIASES}let made: {expected}[array[Name]] = {constructor}([name, name])\n"
    checked = resolve_and_check_inline_entry(accepted)
    made = checked.resolved.program.body.items[-1]
    assert isinstance(made, LetDecl)
    assert repr(checked.node_types[made.value.node_id]).endswith("[array[Name]]")

    source = accepted.replace("[name, name]", "[ref, name]")
    with pytest.raises(AglTypeError) as caught:
        resolve_and_check_inline_entry(source)
    assert span_text(source, caught.value.span) == "ref"


@pytest.mark.parametrize("argument", ["member", "Choice::Some(ref)"])
def test_constructor_context_preserves_aliases_in_widened_fields(argument: str) -> None:
    source = (
        f"{_ALIASES}let member = Choice::Some(ref)\nlet good: Box[Choice[Ref]] = Box({argument})\n"
    )
    resolve_and_check_inline_entry(source)

    source = source.replace("Box[Choice[Ref]]", "Box[Choice[Name]]")
    with pytest.raises(AglTypeError) as caught:
        resolve_and_check_inline_entry(source)
    assert span_text(source, caught.value.span) == ("member" if argument == "member" else "ref")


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


@pytest.mark.parametrize(
    ("known", "value"),
    [
        ("array[decimal]", "[whole, 2]"),
        ("array[Option[int]]", "[some, None]"),
        ("dict[text, Option[decimal]]", '{"a": Some(whole)}'),
        ("array[json]", "[whole, [whole]]"),
    ],
)
def test_nested_values_widen_to_a_partly_known_context(known: str, value: str) -> None:
    checked = resolve_and_check_inline_entry(f"""
record Pair[A, B]
  first: A
  second: B

def second[B](pair: Pair[{known}, B], extra: B) -> B = extra

let whole = 1
let some = Some(whole)
let pair = second(Pair({value}, "x"), "y")
""")
    pair = checked.resolved.program.body.items[-1]
    assert isinstance(pair, LetDecl)
    assert isinstance(pair.value, Call)
    typed = repr(checked.node_types[pair.value.args[0].node_id]).replace("std/option::", "")
    assert typed == f"Pair[{known}, text]"


@pytest.mark.parametrize("run", ['fn(n) => "x"', "[1]"], ids=["result", "shape"])
def test_constructor_fields_reject_a_mismatch_with_a_partly_known_context(run: str) -> None:
    source = f"""
record Job[A, B]
  run: A
  extra: B

def start[B](job: Job[int -> int, B]) -> unit = ()

start(Job({run}, 1))
"""
    with pytest.raises(AglTypeError) as caught:
        resolve_and_check_inline_entry(source)
    assert span_text(source, caught.value.span) == run
